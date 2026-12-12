# 记忆检索工具（`memory.query` / `memory.read`）新增

## 结论

H 的回合上下文里，"助手记得什么"只能带 24 条 / 4 KiB / 每域只读 64 行；超出部分只留下一句
"N more remembered entries did not fit this turn's budget"，而模型能用的记忆动词只有
`memory.remember`——`memory.query` / `memory.read` 一直只是客户端 RPC 方法（
`pet-harness::memory_service`），模型叫不到。于是"还有 6 条"对模型是死路：它知道有，读不到。

本批把这两个名字同时做成**模型可调用的只读工具**，复用 store 现有的
`memory_query_page` / `memory_read`，不新写查询、不改预算、不新增写入路径：

- 身份由宿主绑定（store 自己的 profile、进程的 workspace/persona、本回合的 session），模型只能
  **收窄**看哪个域，不能点名别的工作区、别的角色、别的会话；
- 一页有上限（≤50 行，默认 20；查询答案 16 KiB，单条 8 KiB），没带完的条数与继续用的 `cursor`
  都写在答案里；超预算时用更小的 `limit` 重读，保证 cursor 落在"真正看过的最后一行"之后，
  跟随时不跳行、不重复；
- `memory.read` 对"不是你的"和"不存在"给同一个答案，id 不能当存在性探针；
- 凭据形状的文本永不回放（替换为 withheld 标记），因为 legacy import 的行没走过写入闸门；
- 没有第二条 `remember` 路径：本模块不写、不改、不归档。

## 问题定位（改动前的三处事实）

| 位置 | 事实 |
|---|---|
| `crates/pet-harness/src/memory_inject.rs` | `MEMORY_INJECTION_MAX_ENTRIES = 24`、`MEMORY_INJECTION_MAX_BYTES = 4 KiB`、`MEMORY_SCOPE_READ_LIMIT = 64`；超出只累加 `omitted` |
| `crates/pet-loop/src/runner/context.rs` | 把 `omitted` 渲染成"还有 N 条没进预算" |
| `crates/pet-tools/src/memory.rs` | 模型侧只有 `memory.remember` |
| `crates/pet-harness/src/memory_service.rs` | `memory.query` / `memory.read` 存在，但是 RPC 面（`pet-rpc` 转发），模型不可见 |

## 改动

### 1. 两个新工具：`crates/pet-tools/src/memory_read.rs`（新增）

| | `memory.query` | `memory.read` |
|---|---|---|
| 参数 | `scope?`(user/workspace/persona/session)、`query?`(≤200 字符，大小写不敏感子串)、`limit?`(1–50，默认 20)、`cursor?` | `entryId` |
| 上限 | 16 KiB | 8 KiB |
| 归档 | 永不返回（`include_archived=false`） | 同上（store 默认） |
| 声明 | `read_only`、`EffectClass::Read`、`ApprovalRequirement::None`、`concurrent_safe` | 同 |

- 参数在 `prepare` 与 `execute` 走同一个 `query_request()`，被授权的页就是被回答的页；未知参数
  一律报名字拒绝（拼错 `scope` 不会退化成"全都给你"）。
- 出口再校验一次：source 返回的行若不在本回合作用域内，整页以 `ExternalError` 拒绝，且**不携带
  被拒的那一行**（与 `recall` 的出站校验同一理由：source 负责读自己的 store，不负责决定本回合能看
  什么）。
- 页超预算时用 `fitted_rows` 的结果重读一次（`limit = 实际放得下的行数`），cursor 因此对应
  "模型看过的最后一行"，而不是 store 返回的最后一行。
- 行渲染 `render_line()` 只此一份，回合提示与工具答案共用。

### 2. 注入侧改为共用渲染：`crates/pet-harness/src/memory_inject.rs`

- 删掉本地 `render_entry()` / `origin_label()`，改为
  `pet_tools::render_line(&view_of(&entry))`；模块文档同步改写（"格式在本模块决定"已不成立）。
- 行格式逐字节不变（`[scope/kind] text (id …, revision …, observed …, source: …, pinned,
  待复核…, status: …)`），`contracts/system-prompt.expected.md` 的注入行仍是同一串：已核对。
- 连带效果：凭据形状的文本在**注入通道**也被替换为 withheld。此前只有写入闸门拦截，legacy
  import 的旧行可能被注入进提示——这条洞一并堵上（`render_line` 单测覆盖）。

### 3. 存储适配器：`crates/pet-harness/src/memory_read.rs`（新增）

- `view_of(&MemoryEntry) -> MemoryEntryView`：全仓唯一的行投影，注入、查询、单条读共用。
- `StoreMemoryRead`：`profile` = `store.profile_id()`，`workspace/persona` = 进程启动时给的值
  （空串视为未命名），`session` = `ctx.identity.session_id`。
- 默认查询 = `user` + 本 workspace + 本 persona；`scope: "session"` 才把本会话加进来
  （与注入"永不注入 session"一致，查询只在被点名时读自己的对话）。
- `read`：先 `store.memory_read`（已按 profile 过滤），再按 `MemoryReadScope::covers` 过滤；
  不属于本回合作用域的行返回 `None`。

### 4. 注册与权限

- `crates/pet-harness/src/harness/tool_table.rs`：与 `memory.remember` 同处注册两个工具，source
  用同一个 `StoreMemoryRead`（open 与每次 rebuild 共用一个构造点，不会漂）。
- `crates/pet-permission/src/lib.rs`：`allowed_tools` 增加 `memory.query` / `memory.read`。理由写在
  注释里：两者 `read_only`、读的就是本回合上下文已经读过的那批行、不能越权扩张作用域；在
  headless（无人可答）回合里，一个 Ask 就是 Deny，而那正是本批要消掉的死路。
- `crates/pet-permission/tests/exec_tier.rs`：预批准工具清单加上这两个名字，deny/全局开关仍生效。

### 5. 提示与文档

- `crates/pet-loop/src/runner/context.rs`：`omitted` 句子仍是**只报数**，不点名工具——`pet-loop`
  不依赖 `pet-tools`，为一句提示新增依赖边不划算；补一句"这是预算，不是全量记录"。工具自己的
  description 逐字写给这个场景（"when the remembered section ... did not fit everything"）。
- `docs/MEMORY-DATA-CONTRACT-2026-11-16.md`：新增"同样的名字也是模型工具"小节（三个工具、各自
  边界、哪些动词**不**给模型），并修掉"harness 尚未把记忆注入回合"的过期说法。

### 6. 契约快照

`cargo run -p xtask -- snapshots --write` 刷新两份模型可见快照：

- `contracts/system-prompt.expected.md`：工具列表与"预批准"行各多两个名字；
- `contracts/tool-schemas.expected.json`：新增 `memory.query` / `memory.read` 两条声明。

## 没有改的东西

- 三个注入预算（24 / 4 KiB / 每域 64 行）未动；本批只让超出的部分可读，不放大提示成本。
- `memory.remember` 未动（没有第二条写入路径、没有放宽闸门）。
- `pet-store` 未动（查询、游标、可见域规则全部复用）。
- RPC 面（`memory_service`）未动，客户端行为不变。

## 验证记录

工作目录：`D:/dsh-pet-4.5/worktrees/harness-4.5`。

| 命令 | 退出码 | 结果 |
|---|---:|---|
| `cargo test -p pet-tools --lib memory` | 0 | 12 passed（含 9 项新工具单测：行格式、凭据扣留、作用域 covers、分页计数、空页、跨工作区拒绝、只读声明、参数边界） |
| `cargo test -p pet-harness --lib memory` | 0 | 10 passed（注入 4 + 存储适配器 6：默认域、会话域、关键词、跨工作区按 id 不可读、分页不重不漏、view 投影） |
| `cargo test -p pet-harness --test h0_w16_d5c_memory_read_tools` | 0 | 5 passed（真实回合：截断找回 24+6→30、关键词/域收窄、跨工作区不出现、空页自述、越界 limit 被拒） |
| `cargo test -p pet-harness --test h0_w16_d5b_memory_turn` | 0 | 8 passed（既有注入行为未回归） |
| `cargo test -p pet-harness --test h0_cont` | 0 | 46 passed（含"快照与注册表必须逐字相同"的工具清单断言） |
| `cargo test -p pet-permission --lib` | 0 | 51 passed |
| `cargo test -p pet-permission --test exec_tier` | 0 | 14 passed（含新名字的预批准 + deny 覆盖） |
| `cargo test -p pet-store --lib memory` | 0 | 4 passed |
| `cargo test -p pet-loop --lib` | 0 | 165 passed |
| `cargo run -p xtask -- snapshots --write` | 0 | wrote 2 snapshots |
| `cargo run -p xtask -- check` | 1 | 2 个 error，均为 **预存在** 的 ipc baseline 漂移（见下），模型可见快照本身一致 |
| `cargo fmt --check` | 1 | 仅 `crates/pet-harness/tests/fish_school_continuous.rs`（非本批文件） |
| `cargo build -p pet-harness --bin pet-harness` | 0 | 重编成功 |

重编译的 `target/debug/pet-harness.exe` SHA-256：

`9c8b011544ad1ad6c5901e9127af368a59b680f9b9a78b71ad534312254f1bb0`

## 未验项 / 范围 / 已知环境噪声

1. **`xtask check` 的红与本批无关，但也未修。** 报错是
   `ipc: declaration digest 73aff71… != frozen de19b7…`。证据：`crates/pet-types/src/contracts/ipc.rs`
   在 08:30 被改（本批未触碰 `pet-types`），08:32 有一次 `generate` 重写了 `contracts/ipc.schema.json`，
   而 `crates/pet-types/baseline/contracts-semantic-baseline.json` 仍停在 2026-11-13 的冻结值；上一批
   `RESPONSES-TRANSPORT-FIX.md` §7 也记着"`xtask check` 未跑"。冻结基线属于需要批准的语义变更，不在
   本批授权范围内，故意未动。
2. 本机同时有一个 pet 仓库的 pytest 套件在跑，反复占用 `target/debug/pet-harness.exe`，导致若干次
   `cargo test` / `cargo build` 以"拒绝访问"失败，靠重试拿到链接窗口。这不是本批引入的问题，也没有
   去杀别人的进程。
3. 未跑真实 provider 回合（`ScriptedProvider`），未跑全量 `pet-harness` 测试矩阵（163 个测试文件）
   与 pet 侧 pytest；本批验收点是 memory/tool 聚焦面 + H 重编。
4. `cargo fmt --check` 的 `fish_school_continuous.rs` 差异是上一批留下的，未改。
5. 未提交任何改动。

## 整洁性自检

- **单一事实源。** 行格式只剩 `pet_tools::memory_read::render_line` 一处（注入了删掉 `render_entry`
  / `origin_label`）；行投影只剩 `pet_harness::memory_read::view_of` 一处；凭据扣留规则只在
  `render_line` 里，两条通道自动同规则。
- **责任边界。** 新模块 = 记忆的读侧（两个动词、一个端口），写侧仍在 `memory.rs`；store 适配器在
  harness（store 的持有者），`pet-tools` 依旧不持有 store 句柄，也没有新增
  `pet-tools -> pet-store` 边。
- **改动半径。** 加一条记忆读取能力只碰了：工具模块、适配器、注册点、权限清单、提示文案、文档、
  快照；`pet-store` / RPC / runner 逻辑零改动。
- **合并的重复。** 工具名常量沿用 `MEMORY_SCOPES`/`MEMORY_KINDS`；新测试里删掉未用的 `SESSION`。
- **看到但不动的**：`pet-loop` 的 `omitted` 句子不点名工具（见 §5 理由）；`memory.query` 不开放
  `includeArchived`（归档/遗忘的通知不是"助手相信的事"，给模型开这个开关只会扩大面）；
  `fish_school_continuous.rs` 的 rustfmt 漂移与 ipc baseline 漂移都属本批之外。
