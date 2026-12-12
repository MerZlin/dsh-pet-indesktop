# 本地 auth（`authMode`）契约小审 — 2026-11-28

审查对象：`D:/dsh-pet-4.5/worktrees/harness-4.5`（分支 `main`，全部文件 untracked，本批改动 mtime 2026-11-28 21:28–23:17）。
审查方式：**只读静态审查**。未执行 `cargo` / `pytest` / 构建 / provider 真实调用 / keychain 读写 / `git` 任何写操作，未修改任何源码。

## 结论

| 待审问题 | 结论 |
|---|---|
| bearer 旧文档 / 旧 argv 不变 | **PASS**（无默认值注入、无键集破坏；argv 仅新增可选旗标） |
| `none` 无 key、无 `Authorization` | **PASS**（适配器层三处请求同一判定；启动层有真实 loopback 用例） |
| 角色子进程快照冻结 | **PASS**（同一份目录读取既建 provider 又冻结；续跑不回退 live 文档） |
| schema / manifest 是否真不需新增字段 | **PASS**（`configDocument` 是开放对象；`schemaSha256` 只覆盖 `*.schema.json` 文本；校验 `code` 是 pattern 不是 enum） |
| UI 是否让不认证只对 `openai_chat` 生效、且不复制协议名单 | **BLOCKED**（UI 侧根本不存在；`contracts/config.md` §6.4 引用的 BACKLOG 登记**不存在**） |

**总判定：BLOCKED（2 项阻断，均在"这一批能不能按完成验收"的层面，都不需要改 Rust 行为）。**
Rust 契约本身自洽、fail-closed，可判 PASS；阻断项是文档-登记-端到端三处未闭合。

## 阻断项

### B1　`contracts/config.md` §6.4 声称的延期登记不存在

`contracts/config.md:216-220` 写明"字段目录与 `runtime.describe` 的扩展登记在 BACKLOG（'面板需要一行 `认证方式`'）"。

实测：`docs/BACKLOG.md`（§17 指定为权威表）与 `.scratch/BACKLOG.md` 均无 `认证` / `authMode` / `auth-mode` 任一字样（`grep` 全表零命中）；产品侧 `petcore-5.0/docs/*.md` 亦零命中。

后果与规则冲突：AGENTS.md §17 "延期必须立刻写进 BACKLOG，只在对话里说的算丢了"；本批恰恰把最重要的用户可见部分（面板那一行、`runtime.describe` 的认证事实）延期，并以"已登记"作为验收理由。文档指向不存在的登记，比没写更坏——下一个批次会照这句话去 BACKLOG 找，找不到就当没这回事。

修法（二选一，都只动文档）：把该条目按 §17 五要素（来源/状态/下一步/阻塞/验收）写进 `docs/BACKLOG.md`；或删掉"登记在 BACKLOG"这句，改成明确的"未登记，本批不做"。

### B2　"不认证只对 `openai_chat` 生效"的 UI 要求无从验收：UI 不存在，且运行中的进程不会因为保存而改变

四个事实叠加：

1. **产品侧没有任何 `authMode` / `bearer` 代码。** `dsh-pet-src` 与 `petcore-5.0` 全仓 `*.py` 无 `authMode`、`auth_mode`、`auth-mode`、`bearer`、`openai_chat`、`credentialRef` 任一命中；唯一的连接页 `pet/chat/ai_settings_page.py` 仍是旧的单 provider 表单（无协议概念）。
2. **父进程的认证方式来自 argv，且只在启动时解析一次。** `main.rs:710` `provider_and_target` 在 `serve` / `run` 启动期调用一次；文档里的 `connections[].authMode` 只有子进程路径（`runner.rs:492`）和续跑路径（`runner.rs:451`）读。所以"面板存了 `none`"这件事，对已经起着的父进程**没有任何作用**——它照旧发 `Authorization`。
3. **保存应答会把这件事说成"已生效"。** `config_service.rs:1375 activation_for`：`connections[].authMode` 不在 `RESTART_ONLY_PATHS`（`config_service.rs:192-210`），于是空闲时答 `Activation::Applied`、忙碌时答 `NextTurn`。对这条字段两个答案都不成立：只有重启父进程才可能换掉那个头。这是继承下来的既有语义（整个 connections 命名空间都这样），但 `authMode` 让它第一次变成一句**关于凭据会不会外发的假话**。
4. **没有"运行值与保存值是否一致"的呈现。** `describe_with_turn` 有 `modelAgreesWithConfiguration`（`config_service.rs:718-729`）专门暴露"面板说 A、进程跑 B"；认证方式没有等价物。

所以任务里那句"UI 是否让不认证只对 `openai_chat` 生效"——答案是**没有 UI，谈不上生效**；而只要按现在的 `activation` 语义接上面板，用户点完保存会看到"已生效"，实际凭据仍在发。

本批不必改 Rust 行为，但结项前必须落一条：把 `connections[].authMode` 加进 `RESTART_ONLY_PATHS`（或给它单独一条 next-launch 语义），并在 `runtime.describe` 加一条 auth 的一致性事实；配套条目写进 BACKLOG（与 B1 同一条即可）。

## PASS 项的证据与残留

### 1. bearer 旧文档 / 旧 argv 不变

- 校验器**只读不写**：`config_service.rs:2263-2264` `None | Some(Value::Null) => {}`，`2265-2266` 显式认可 `bearer`；`patch` 走 `merge_patch(base, patch)` 后原样 `candidate` 入库（`config_service.rs:583-604`），没有补默认值，所以"没有这个键的旧文档读回来逐字相同"成立。
- 连接对象的键集是封闭的，但封闭点只在**顶层**（`config_service.rs:2173-2186` 的 `known` 数组是 `connections / assistantModelRef / sessionModelRefs / fishSchool / provenance`），连接内部没有白名单，所以新键不会触发 `unknown_field`；反向也确认：`authMode` 是被显式解析的，不是被忽略掉的。
- argv：`main.rs:355-358` 未给旗标即 `AuthMode::Bearer`；`clap_lite` 对未知旗标不校验、不拒绝，所以给老调用方传的老参数一字不变仍可用；帮助文本是**追加**（`main.rs:78/109-121`），旧的用法行保留。
- 默认值只有一处权威定义：`auth.rs:42-43`（`#[default] Bearer`），文档、快照、argv 三个接缝都走 `AuthMode::default()` / `AuthMode::parse`。

### 2. `none`：不读 key、不写头

- 读不读环境变量由模式决定：`openai.rs:633-645`（`None => String::new()`，`Bearer` 才 `env::var`）；`main.rs:747-759` 同一规则（并给出"传 `--auth-mode none`"的提示）。
- 头只在一个地方决定：`auth.rs:162-167` `Credential::authorize`；两个请求点都用它——`openai.rs:570`（`GET /models`）与 `openai.rs:909-910`（streaming，工具回传复用同一条流）。`Credential::for_mode` 在 `none` 下把 key 清空（`auth.rs:142-147`），`build` 拒绝 `none`+非空 key（`openai.rs:670-675`），`with_key` 在 `none` 下返回 `None`（`openai.rs:653-655`）。
- 空 key 的红字路径安全：`pet-kernel` `redact_secrets(text, "")` 走 `known_secret.is_empty()` 分支（`pet-kernel/src/redact.rs:54-59`），不会把整段文本打碎或触发 `Bearer` 空 token 替换。
- 测试覆盖到位（未执行，仅读）：`crates/pet-providers/tests/local_auth_none.rs` 三条真实 socket 用例分别覆盖 `/models`、streaming、工具往返两次请求，且每条都配了 bearer 正例；`crates/pet-harness/tests/cli_no_backend.rs:191-279` 是启动级用例——真的往环境里塞 `OPENAI_API_KEY=sk-must-never-travel`，再断言到达 loopback 的请求头里没有 `authorization`。

### 3. 角色子进程快照冻结

- 冻结点：`service.rs:2404-2488` `exec_snapshot`，`authMode` 与 `baseUrl`/`protocol`/`facts` 出自**同一次** `fish.connections` 读取（`service.rs:2407-2452`），且 `spawn_facts.connections` 也是 `fish.connections.clone()`（`service.rs:1586`）——provider 与快照同源，不会一个说 `none` 一个真发头。
- 落盘：随 spawn 行写入（`service.rs:1716`、`service.rs:1853`，`task_record_spawn`）；字段 `tasks/model.rs:454-462`，`skip_serializing_if = "Option::is_none"` 使 `bearer` 孩子**不写这个键**，老行形态不变。
- 读回：`runner.rs:451-454` 从 `target_from_snapshot` 建 provider；`provider_factory.rs:505-513` 老行（None/空）→ `bearer`，读不懂的拼写 → `BadAuthMode` 拒绝（不四舍五入）。
- 续跑不回退：`service.rs:2214-2240` 与 `2114-2127`——快照缺失/不完整一律 `NotResumable`，明确拒绝"按今天的配置重建"，所以冻结是真的冻结。

### 4. schema / manifest 不需新增字段

逐条核对 §6.4 的三句断言，均成立：

- `config.schema.json` 的 `configDocument` 是 `{"type": "object"}`（描述里写明"deliberately open: the namespace decides its own keys"），连接内部字段不在 schema 里。
- `ConfigService::schema()` 的字段目录只列顶层三项（`config_service.rs:503-507`：`connections` / `assistantModelRef` / `sessionModelRefs`），不列连接子字段；本批没有往里加，所以 `schemaReply` 不需要改。
- 新用到的校验码 `enum`、`unsupported` 不会撞 `validationError.code`：schema 里该字段是 pattern `^[a-z][a-z0-9_]*$`，不是 enum（`config.schema.json` `$defs.validationError`）。
- `schema-manifest.json` 的 `schemaSha256` 是**文件文本**的 sha256（`crates/pet-types/src/lib.rs:115`、`xtask/src/lib.rs:210`），`canonicalSha256` 来自声明（`pet_types::canonicalize`）。改 `contracts/config.md` 两者都不动，所以"本批不碰生成物"成立；`docs` 数组只是文件名清单，不比摘要。

### 5. "只有 `openai_chat` 认 `none`" 的确立点

保存期拒一次（`config_service.rs:2267-2284`，`unsupported`，消息里点名 `openai_chat`）；构造期拒一次（`provider_factory.rs:638-642`，`UnsupportedAuthMode`）；argv 期拒一次（`main.rs:375-397`）。三处都对，且都是 fail-closed：**一个错接的 UI 也存不进、跑不起来**（这条是 UI 缺失之外唯一能给的保证）。

## 非阻断问题

| # | 位置 | 问题 | 建议 |
|---|---|---|---|
| P1-1 | `main.rs:382-390` | `none` 白名单写成了**黑名单**：只点名 `anthropic_messages` / `gemini_generate_content` / `openai_responses`，其余一律 `Ok(())`。将来加第五个协议时，`--provider <新协议> --auth-mode none` 会先被放过，再由 `provider_for` 拒——fail-closed 但报错层次错位 | 改成与另两处同向的正判定 |
| P2-1 | `config_service.rs:2272`、`provider_factory.rs:638`、`main.rs:382-390` | 同一条事实（"只有 `openai_chat` 有 `none`"）**三份实现**，其中一份还是反向的。§18 单一真值：这正是"两个地方算同一件事" | 在 `pet_providers` 加 `AuthMode::supported_by(protocol)` / 每协议能力表，三处都调它；`main.rs` 顺带能拿到"这条线不认 `none`"的统一措辞 |
| P2-2 | `clap_lite.rs:16-44` + `main.rs:355-358` | `--auth-mode` 后面**没有值**时（如 `serve ... --auth-mode` end-of-argv，或紧跟另一个 `--flag`），`clap_lite` 把它当布尔旗标，`auth_mode()` 拿到 `None` → 静默 `bearer`。这与本批反复强调的"拼错不许四舍五入成默认值"是同一类缺陷（`--auth-mode nnoe` 会拒，`--auth-mode` 空值却放行） | `main.rs` 里区分"旗标存在但无值"（`args.flag("auth-mode") && args.value(...).is_none()` → 报错），或让 `clap_lite` 支持必需值 |
| P2-3 | `runner.rs:421-434` 的 doc 块 | `snapshot_plan`（`runner.rs:435`）的文档注释**前半段写的是 `role_plan`**（"The plan for a spawn that named a role…"），后半段才写 `snapshot_plan`；而 `role_plan`（`runner.rs:478`）自己一条注释都没有。§18 "开始说谎的注释" | 拆成两块，各归其主 |
| P2-4 | `tasks/service.rs:2446-2449` + `provider_factory.rs:507` | 空串被抹成"缺省"：`exec_snapshot` 用 `.filter(|t| !t.is_empty())` 把 `""` 变 `None`，`auth_mode_of_snapshot` 再把 `Some("")` 也读成 `bearer`。文档侧对空串是**拒**（`parse("")` → `enum`），两侧对同一输入不同裁决 | 快照侧对 `""` 也按"读不懂"拒绝；既然文档存不进空串，这条不会立刻出事，但两份裁决迟早对不上 |
| P2-5 | 测试面 | "旧快照行逐字不变"只有 `roleId` 的序列化断言（`runner.rs:1007-1019`），没有 `authMode` 的等价断言（`bearer` 快照**不写**这个键）；`authMode` 的 `activation` 也没有任何用例 | 补两条：`bearer` 快照 JSON 无 `authMode` 键；`none` 快照写出字符串 `"none"`；`patch` 只改 `authMode` 时断言期望的 activation |
| P2-6 | 启动期 vs 文档期 | `--connection-id` 与文档里那条连接的 `authMode` 可以互相矛盾（argv `none` + 文档 `bearer`，或反之），无任何交叉校验；子进程按文档、父进程按 argv，一条连接上父子的认证方式可以不同 | 产品侧接线时**以文档为唯一真值**（由 harness 在 `--connection-id` 给出时自己读 `authMode`），不要再让调用方各自传一份 |

## 卫生与证据缺口

- **没有任何本批改动之后的测试证据。** 仓里唯一的测试日志 `p1-rust-final-targeted.log`（2026-11-28 05:00）**早于**本批全部改动（21:28–23:17），且内容是上一批的全红输出（`error[E0433] cannot find module syn`、`cannot find type BTreeSet`、`cannot find value MIN_VERIFIER_TIMEOUT_MS`），末尾还有 `xtask check` 的 `artifact-stale`（指向 `petcore-5.0/petcore/harness_client/_generated_manifest.json`）。**它不能当作本批证据读**；本批的实际验证状态是"未知"。我按指令未运行 `cargo`，因此本文对编译与用例的结论全部是静态判读。
- 需要复核的静态编译点（读起来一致，但未编译验证）：`AuthMode` 是 `Copy + Eq` 且 `Serialize/Deserialize` 自实现（`auth.rs:88-108`）→ 满足 `ModelTarget`/`OpenAiCompatConfig` 的 derive 要求；`discover_model` 新增的 `Credential` 参数只被 `main.rs:787` 与 `pet-providers` 测试调用（全仓 grep 无遗漏）；`Credential` 已从 `pet-providers` 导出（`lib.rs:38`）；`std::env::set_var` 出现在测试里但 workspace 是 `edition = "2021"`（`Cargo.toml:19`），不会触发 2024 的 unsafe 要求。
- 工作区污染（非本批，但会让 grep 型验收扫到）：`p1-a2-fix2/`、`p1-a2-remove-guard/`（整棵重复树）、`meta.json`/`meta2.json`、`test-run-1.log`/`test-run-2.log`/`test-blob-debug.log`、`du.exe.stackdump`。`p1-a2-remove-guard/` 里甚至有第二份 `contracts/config.md`（旧版），按路径 grep 时极易误读。

## 一句话给主控

Rust 这一半可以收：默认不漂、`none` 真的不读不写、快照真的冻结、schema 真的不用动。
这一批不能当完成收货的原因只有一个：**用户能看见的那一半（面板那一行 + 运行值一致性）既没做，也没按 §17 登记，而保存应答还会说"已生效"**。
