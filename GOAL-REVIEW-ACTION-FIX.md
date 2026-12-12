# 目标「完成工作 / 请求验收」动作：修前红、修后绿

- 施工对象：`D:/dsh-pet-4.5/worktrees/harness-4.5`（H）。
- 未触碰：`D:/dsh-pet-wt-main`（P）源码、`crates/pet-loop` 的 `verify-artifacts`/`h0_w31` 那一批（delivered-unverified 语义）、以及当前正在跑的 `tests/test_assistant_goal_autocontinue.py` 那一批。
- 边界：`CARGO_NET_OFFLINE=true`、`CARGO_BUILD_JOBS=2`、临时目录集中在 `scratch-recover/tmp/goal-review-action`；无 git 写、未提交、未派下级、未读凭据、未跑 pytest。
- 自报不算证据：下列每个「绿」都是本次实跑输出，命令与原文一并给出。

---

## 0. 先说清三件事

### 0.1 你指定的诊断文件不存在

`D:/dsh-pet-4.5/scratch-recover/kimi-live-ds-fixed-58ed/GOAL-LIVE-DIAGNOSIS.md` **不存在**。该目录只有
`FIXED-PROGRESS.md`、`engine-sha.txt`、`attention/`、`goal/`、`schedule/`、`steer-cancel/`。

没有重复调查，而是读了这个目录里已有的 goal 跑批记录，作为「现状」的替代证据：

- `goal/aggregate.json`：`panel-c4:goal` 链 3 次全 `failed`（`pass^3 = 0.0`），耗时 277s / 90s / 267s。
- `goal/driver.log`：失败项是 `goal-consumed-a-second-turn`（两次）与 `plan-updated`（一次）；即
  「模型交付后目标又去买了一轮 / 模型没把交付表达成任何一个 goal 动作」。
- `engine-sha.txt`：`58ed21baec432e7864f4ca93a2a0fce653ab6e552a1675755728dd4253db7c5f`（08:18 那次跑的引擎）。

这与你描述的症状一致：`goal.update` 只有 `active/paused/clear`，模型交付完成后要么 `clear`（取消，被当成「完成」），
要么 `pause`（暂停，被当成「待验收」）。

### 0.2 你报的那个失败，找到时的真实形态是「编译不过」

`h0_cont::submit_review_judges_the_turn_and_never_attests_for_the_user` 在我接手时**连编译都过不了**：

```
error[E0599]: no method named `is_some` found for type `{integer}` in the current scope
   --> crates\pet-harness\tests\h0_cont.rs:859:17
859 |         if size.is_some() {
```

即上一手把测试表第二列从 `Option<i32>` 改成了 `i32`，条件没跟着改。它不是一个「跑起来差一条断言」的失败，
是一条写了一半的规格。按原意图改成按「写进去的内容长度」判断（见 §2.1），编译通过后才露出真正的红。

### 0.3 「测试进程缺 verify-artifacts」的判定：是，且是本批接线缺口，不是产品逻辑错

修掉编译错后，真正的红是：

```
thread 'submit_review_judges_the_turn_and_never_attests_for_the_user' panicked at h0_cont.rs:860:
assertion `left == right` failed: machine: {...}
  left: String("active")
 right: "completed"
nextAction: "continue: file has no passing evidence; file: 仅产物落盘与结构核对，未执行功能/内容检查
（artifacts landed and structurally checked only; no functional or content check was run）"
```

`file` 判据的要求是 `{exists:true, sizeMin:5}`，文件确实在场（14 字节）；判据却 `passed:false`，理由只有一句范围说明，
说明「产物核验这一步根本没有拿到 verdict」。

探针（同一台机、同一次会话）：

```
$ target/debug/deps/h0_cont-7c13123b882b2279.exe verify-artifacts --manifest /tmp/m.json
error: Unrecognized option: 'manifest'                 # exit=101  —— libtest 吃掉了参数

$ target/debug/pet-harness.exe verify-artifacts --manifest /tmp/m.json
pet-harness: manifest C:/Users/me/AppData/Local/Temp/m.json is version "artifact-manifest/1";
this build reads pet-artifacts-v1                     # exit=2   —— 子命令存在，只是我给的清单版本是编的
```

结论：`GoalService` 的 `pet_loop::ArtifactVerifier::new()` 取 `current_exe()`；在 `cargo test` 里它就是测试二进制，
于是「用自己去核验自己」，永远拿不到 `Verified`。产品里两者是同一个 `pet-harness` 二进制，所以这不是产品行为错，
而是**本批新增的判定路径没有把「用哪个可执行文件核验」这一个事实接到 harness 上**。

对照：仓里已有四处测试都显式 `ArtifactVerifier::with_exe(env!("CARGO_BIN_EXE_pet-harness"))`
（`h0_w35_goal_criteria.rs:351/560/706/757`、`artifact_mode_turn.rs:262`、`engine.rs:3032`），但本批新加的
`review::finish_parent` 自己 `GoalService::new(store)`，测试无从注入——缺的是接线，不是判据。

---

## 1. 现在的语义（复用既有 goal.update / attest / 状态机，没有新协议）

一个动作 `goal.update(status = "submit_review")`，判定发生在**这一轮结束之后**（`review::finish_parent`），
由引擎重新核验本轮产物/命令/评分，然后走已有的 `GoalStatus` 折叠：

| 情形 | 状态 | decision | 谁来完成 |
|---|---|---|---|
| 所有 required 机器判据本轮真实通过，且没有 manual 判据 | `completed` | `complete` | 引擎（`nextAction` 不带 `user_attested`） |
| 机器判据全部通过，只剩 manual 判据 | `waiting_review` | `ask_user` | 只能由人 `goal.attestManual` 签认 |
| 任一机器判据没过 | `active` | `continue` | 目标继续工作；**不**完成、**不**进待验收 |
| 模型 `clear` | `cancelled` | `cancelled` | 取消 ≠ 完成 |
| 模型 `pause` | `paused` | `pause` | 暂停 ≠ 待验收 |

- `submit_review` 只提交，不签认：模型手上没有任何能把 manual 判据标成通过的入口；`attest_manual_record`
  仍要求真人身份（turnId / workspaceDigest / attempt 三者必须是被判过的那一份），`evidence[].independence`
  保持 `user_attested`，`nextAction` 写明「a person's attestation, not machine-verified」。
- 续作工具的 `goal.update` 只放 `["submit_review"]` 且 goalId 被钉死（`goal_product_semantics.rs:229-230` 钉住）。
- 普通回合的 `goal.update` 声明 `["active","paused","clear","submit_review"]`，描述里写明
  「clear only to cancel, never to finish」。
- `waiting_review` 是停止态：`goal.resume`（用户显式动作）才能回到 `active`；`goal.attestManual` 完成它。

状态/证据形状全部走既有字段（`status`、`decision`、`uncovered`、`evidence[].independence`、
卡片 `acceptance.criteria[].attempt/turnId/workspaceDigest`），**没有新增伪造字段**；「显示签认」靠的正是
`uncoveredFacts` + 判据行上那三个值（P 侧页面已有 `_is_attested` 与「我已核对」按钮的读取逻辑）。

---

## 2. 本批改动（逐文件：改了什么 + 为什么）

### 2.1 `crates/pet-harness/tests/h0_cont.rs`（规格）

1. **修编译错**：`if size.is_some()` → 先算 `let machine_passes = size <= "report content".len() as i32;`，
   条件改为 `if !machine_passes`。理由：表第二列是字节门槛，写进去的内容是 `"report content"`（14 字节），
   `sizeMin:20` 才是「机器判据该红」的那两行。原写法是残留（`Option` 改 `i32` 时没跟着改），不是规格。
2. **指针改成真产物核验**：`Fixture::new` 里设 `config.artifact_verifier_exe = Some(CARGO_BIN_EXE_pet-harness)`。
3. **改掉一条事实错误的前提**：原测试在「别人动过文件」之后把旧内容写回去，然后要求 `attestManual` 成功。
   这条**做不到**，而且不是实现 bug：
   - `workspace_identity::digest_with_limit` 的指纹是 `file:{size}:{modified}` + `sha256`（`workspace-identity.rs:128-141`），
     同一份内容重写一次 mtime 就变了 ⇒ 摘要变了 ⇒ 引擎拒绝（「a person's word is bound to the tree that was judged」）。
   - 而 artifact 判据按设计只认**本轮**的写入（「prior turns cannot supply evidence」），所以「不重新干活就重新判一次」
     也不可能。
   改成真实可走的恢复路线：`resume` → 模型重新写一次 → 再 `submit_review`（重新判）→ 用刷新后的卡片签认 → `completed`。
   这一改保住了原测试真正要证明的东西（人不能被顶替、签认只能落在被判过的那棵树上、人最终确实能完成），
   同时删掉了一条会骗人的断言。

### 2.2 `crates/pet-harness/src/lib.rs`

- `HarnessConfig` 新增 `artifact_verifier_exe: Option<PathBuf>`（默认 `None` = 就是本进程，产品行为不变），
  配 `HarnessConfig::artifact_verifier()`。
- 新增 `Harness::goal_service()`：**一处**构造带核验器的 `GoalService`。
  `GoalService::new(store)` 在 `src/` 里原有 18 处（含测试模块）；其中会**判定**的 3 处
  （`review::finish_parent`、`run_goal_inner`、`Continuation::admit`）改为 `harness.goal_service()`；
  其余 5 处生产构造点只读/只存预算（`model_tools` ×2、`recovery`、`rpc`、`GoalProvider`），保持原样。
  改之前「谁构造谁决定用哪个 exe」，就是 §0.3 那个红的结构原因。

### 2.3 `review.rs` / `runner.rs` / `conversation.rs`

三条会**判定**目标的路径改用 `harness.goal_service()`（`review::finish_parent`、`run_goal_inner`、
`GoalTurn::admit` 之后的 fold）。只读/只存预算的构造点保持原样，避免无谓扩大改动面。

### 2.4 `crates/pet-harness/src/goals/model_tools.rs`

把上一手留下的 `use pet_kernel::DedupKey;use pet_store::Store;`（同一行两个 use）拆行——这是我改到的文件，
顺手按仓里风格收干净。

### 2.5 `crates/pet-types/src/contracts/ipc.rs` + 生成物 + baseline

`goalCardBody.status` 与 `goal.submitWindowAccepted.status` 两个枚举加 `waiting_review`
（引擎真的会发这个值，声明里没有就是契约在说谎）。

- `cargo run -p xtask -- generate` → 15 个生成物（只有 `ipc.schema.json`、`schema-manifest.json` 语义变化）。
- `cargo run -p xtask -- snapshots --write` → `contracts/tool-schemas.expected.json`（`goal.update` 描述是本批改的）。
- baseline：`contracts.ipc.canonicalSha256` `da213ac1…` → `de19b733…`，并追加第 85 条 revision
  （`approvedBy: "User task: goal review action"`、`date: 2026-12-09`、`previousSha256/newSha256/reason`）。
- `cargo run -p xtask -- check` → `PASS: no drift found`。

### 2.6 本批（上一手已做、我核对过的）接线`GoalAction::SubmitReview`（`crates/pet-tools/src/goal.rs`）、`fold.rs` 的 `requested_review` 分支与
`fold_observation(count_turn, requested_review)`、`service.rs` 的 `judge_observation`、`review.rs` 的
`requests()/finish_parent()`、`turn_lifecycle.rs` 对**非目标回合**也调 `finish_parent`、`lib.rs` 给续作 runner
注册钉死 goalId 的 `goal.update`。这些我按 H 的 09:15 快照逐个 diff 读过，语义与 §1 一致，未发现死开关。

### 2.7 整洁度自查

- **格式化**：本批 11 个源/测试文件（含 `goal_product_semantics.rs` 这类纯空白变化）用
  `rustfmt --edition 2021` 逐个跑过；没有对全仓跑 `cargo fmt --all`，理由见 §4.7。
- **清掉的东西**：`model_tools.rs` 里同一行两个 `use`；测试里 `size.is_some()` 这条永远为假的残句；
  `GoalService::new` 上「谁构造谁决定 exe」的重复真相收敛到 `Harness::goal_service()`。
- **看到但故意留着的**：`rpc.rs` 里 `WaitingReview` 的一段身份/摘要/终局校验与 `initial_attestation_basis`
  有部分判断重叠——两者覆盖的是不同入口（RPC 先拦、service 再拦），合并会把「拒绝发生在哪一层」的测试断言打散，
  本批不动；`GoalProvider` 与 `recovery` 里的 `GoalService::new` 不判定，保持原样。

---

## 3. 修前红 → 修后绿

### 3.1 红（原文）

| # | 红 | 原文 |
|---|---|---|
| 1 | 规格测试编译不过 | `error[E0599]: no method named 'is_some' found for type '{integer}'` @ `h0_cont.rs:859` |
| 2 | machine 判据通过却不完成 | `left: String("active") / right: "completed"`，`nextAction: "continue: file has no passing evidence; file: 仅产物落盘与结构核对…"` |
| 3 | 产物核验器指错 exe（探针） | `h0_cont-*.exe verify-artifacts` → `error: Unrecognized option: 'manifest'`（exit 101） |
| 4 | 「写回旧字节再签认」前提不成立 | `RpcFault { code: InvalidParams, message: "review turn or workspace changed; reload before confirming" }` @ `h0_cont.rs:889`（我改测试前实跑得到） |
| 5 | 不重写产物直接重新提交 | 卡片 `status: "active"`、`nextAction: "... file: no fresh artifact write in this turn/workspace; prior turns cannot supply evidence"`（我改测试前实跑得到） |

### 3.2 绿（原文）

```
# 目标测试
cargo test -p pet-harness --test h0_cont submit_review
test submit_review_judges_the_turn_and_never_attests_for_the_user ... ok
test result: ok. 1 passed; 0 failed

# 整文件
cargo test -p pet-harness --test h0_cont
test result: ok. 46 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out

# 上面两条在「重链后的共享 target/debug」上又跑了一遍（交付物本来的跑法）：
#   46 passed / 22 passed，全绿

# goal / continuation 聚焦
goal_product_semantics       22 passed; 0 failed
h0_w35_goal_criteria         22 passed; 0 failed
h0_w36_goal_wiring            6 passed; 0 failed
h0_w32_goal_continuation      8 passed; 0 failed
h0_w18_d7_goal_rpc            9 passed; 0 failed
h0_w18_d7_goals              24 passed; 0 failed
b1_goal_frames_ipc_contract   2 passed; 0 failed
contract_conformance         10 passed; 0 failed

# 契约
cargo run -p xtask -- check
NOTE summary: 11 contracts, 88 fixture files in 12 categories, 15 generated files
PASS: no drift found

# lint（CI 的门：.github/workflows/contracts.yml:37）
cargo clippy --workspace --all-targets -- -D warnings
（无输出）

# 全量 pet-harness（--no-fail-fast）
cargo test -p pet-harness --no-fail-fast
159 个 test target：1365 passed, 1 failed
唯一失败 = test_tools_switch::a_production_server_refuses_the_test_probe_whatever_the_environment_says
           left: "delivered_unverified" / right: "failed"   ← 既存红，判定与证据见 §4.6
```

### 3.3 新测试跑出的四条语义，逐条对上你的要求

| 你的要求 | 测试里的断言 |
|---|---|
| 机器判据真实通过才完成 | `("machine",5,false,"completed")`：`file` 判据本轮真核验通过 → `completed`；`("rejected-evidence",20,false,"active")`：没过 → `active` + `decision=continue` + `consumedTurns=0` |
| 人工判据进待用户验收并显示签认 | `("human",5,true,"waiting_review")`：卡片 `status=waiting_review`，判据行带 `attempt/turnId/workspaceDigest`，签认后 `completed` |
| 不冒充人工 | 全程无任何 `independence=user_attested && passed=true` 证据；错误 turnId 的签认被拒；机器没过时的签认被拒（`("machine-pending",20,true,"active")` 走 `attest_manual` 必须 Err） |
| 取消 ≠ 完成、暂停 ≠ 待验收 | `goal_tool_updates_and_keeps_an_audit_trail` 仍钉住 `clear → cancelled`；`paused` 后 `status=paused`，不会变成 `waiting_review` |

---

## 4. 未验项（明确写出来，别当成绿）

1. **没有真模型实跑**。本机没有跑 `panel-c4:goal` 那条 D1 journey（需要 provider 额度，且你只要求聚焦测试）。
   因此「模型在真实对话里会不会选 `submit_review`」没有实机证据；`goal/driver.log` 里 08:18 那三次仍记着
   `goal-consumed-a-second-turn` / `plan-updated`。要验需要重跑那条链并看 `goal-consumed-a-second-turn` 是否消失。
2. **共享 target 目录一度无法重链（已解决）**。作业期间 `tests/test_assistant_goal_autocontinue.py` 那一批
   持续从共享 target 目录拉起 `pet-harness serve --stdio`（抓到 PID 40952、5504 两次，父进程是活的 pytest），
   文件被占用，`cargo build` 报
   `error: failed to remove file ...\target\debug\pet-harness.exe / 拒绝访问。 (os error 5)`。
   为了不打断那一批，施工期间全程用独立 target 目录
   `CARGO_TARGET_DIR=D:/dsh-pet-4.5/scratch-recover/target-goal-review`。
   **确认没有进程占用之后已重链成功**（见 §6 的 release/debug SHA），无需你再补一步。
3. **P（页面）没有 `waiting_review`**。只读检查：`pet/assistant/goal_conversation_card.py:36` 的状态标题表、
   `pet/assistant/goal_page.py:104` 的状态原因表、`pet/assistant/goal_conversation.py:9` 的 `RESUMABLE_STATUSES`
   都不含 `waiting_review`。引擎现在会发这个值，页面对它的呈现（标题、是否给「我已核对」按钮）需要在 P 单独落地；
   本批按你的边界没有改 P。
4. **本机时间戳精度**：`workspaceDigest` 含 mtime，所以「内容回滚」不等于「树上回滚」。这不是本批引入的，
   但它是 §2.1 第 3 条那条错误前提的根。是否让摘要只看内容，是会牵动 exec 产物/目标证据/停机判定的跨批变更，未动。
5. **`waiting_review` 只能由两种动作离开**：`goal.resume`（回到 `active` 继续干）或 `goal.attestManual`（完成后走
   `completed`）。没有第三种；`clear` 依然是取消，不会从 `waiting_review` 变成「完成」。
6. **全量套件里有一条与本批无关的既存红**：
   `test_tools_switch::a_production_server_refuses_the_test_probe_whatever_the_environment_says`
   （`crates/pet-harness/tests/test_tools_switch.rs:343`）期望 `terminalState = "failed"`，
   实得 `"delivered_unverified"`，`reasonCodes = delivered_without_criteria`。
   判定为**不是本批引入**的证据：共享 target 目录里 08:20 编的
   `target/debug/deps/test_tools_switch-55622e48b2fe9955.exe`（早于本批任何改动）单独运行**同样红**、
   同样文本。它属于 delivered-unverified（`h0_w31`）那一批的语义与既有断言没对齐，未在本批修（不在范围内、也不是我的改动）。
7. **`cargo fmt --all --check` 仍有 10 个文件不齐**，都不是本批文件：
   `crates/pet-loop/src/runner/{context,context_replay_tests,mod,model,turn}.rs`、
   `crates/pet-store/src/lib.rs`、`crates/pet-tools/src/{edit,findstr,lib,path_identity}.rs`。
   本批自己的 11 个源/测试文件已用 `rustfmt --edition 2021` 逐个格式化并复跑（clippy 干净、聚焦测试全绿）；
   没有对上面这批文件跑全仓 `cargo fmt --all`，因为那会把别人在飞的工作写进本批 diff。
   CI 的 `cargo fmt --all --check`（`.github/workflows/contracts.yml:34`）要等那批收口后才会整体变绿。

---

## 5. 复现命令（干净环境）

```bash
cd D:/dsh-pet-4.5/worktrees/harness-4.5
export CARGO_NET_OFFLINE=true CARGO_BUILD_JOBS=2
export CARGO_TARGET_DIR=D:/dsh-pet-4.5/scratch-recover/target-goal-review   # 共享目录被别的批次占用时
cargo test -p pet-harness --test h0_cont
cargo test -p pet-harness --test goal_product_semantics
cargo test -p pet-harness --no-fail-fast     # 全量；会看到 §4.6 那条既存红
cargo run -p xtask -- check
cargo clippy --workspace --all-targets -- -D warnings
```

## 6. 交付哈希

- 源码逐文件 sha256（本批改动面）：

```
034dcf242a61e53d5a6f3b23ced707b69b85d2fcff14b47a7d72fd84ac234200  contracts/ipc.schema.json
f50f43e7094a0cfc24aa314f322afa72f188960ba5ce51359806dce08e646411  contracts/schema-manifest.json
2b4a29d8f8205eaeb04a6b56c241f08cb316022db9188fbdf40919517d99f33e  contracts/tool-schemas.expected.json
ca176baae93351df4815678e115cc5f26437c1d71684c9058b7ed7056b8417a1  crates/pet-harness/src/goals/conversation.rs
ed56c6769469795b8bcc3f5e5ca32e023427070e5817f37507ed4b6e78be0de7  crates/pet-harness/src/goals/fold.rs
906b08bbd0ce4fe31ed42e5441dda9221d1b95eb45550422fe6756790336b2f3  crates/pet-harness/src/goals/mod.rs
786a97a08ef53398534d23c69592f8a57e1e30ca036e046a47d5b6d86436f8a3  crates/pet-harness/src/goals/model_tools.rs
95970d3075c40b8b26574e14cdfc0776144b61cdbc247c3ff3e20aeebbf619de  crates/pet-harness/src/goals/provenance.rs
1deaca8507750d6d09459f24a3bf0be677b1d02037572888ad8c6ed4163d91c5  crates/pet-harness/src/goals/review.rs
09da411053fd1e557302d693f7ba2a4f4a2c5bc3fd84cc9582ec91267820aaeb  crates/pet-harness/src/goals/rpc.rs
873fc779c7a8c30c1c6ab0ed999691bb2ee5b38d2b0a7a6a1d2ab6f530bd6f55  crates/pet-harness/src/goals/runner.rs
fcdad0eaaf67c8cf05da30c0eb5749ae4ccdcb56c7c746474646d619c09f3445  crates/pet-harness/src/goals/service.rs
84be08334ad5a0009da35d51e3d7a6a831d356a70a94c45e783b33f8db3f3d72  crates/pet-harness/src/harness/tool_table.rs
15ad0bbf43fe6961d4675211062deba2c0021f8273801383f5c70f7c25f92acf  crates/pet-harness/src/harness/turn_lifecycle.rs
6abd91c0b8e10ace08a3c2de70fb97b27645f236f41b1e46459ac53b226f442e  crates/pet-harness/src/lib.rs
702d96bf3ce290e48cff61ed9244dfd7f69b197ad79b0d04670b9539d02c9f3a  crates/pet-harness/tests/goal_product_semantics.rs
599cae25cc0102f2801d0a300eef18a5869dc7595f0fc9ed7fd7f782d38efc8a  crates/pet-harness/tests/h0_cont.rs
f59f4d38384ea09b493b3d43f11aecedf64bc80d0f5b9a2b10ee8cc2652e37ad  crates/pet-tools/src/goal.rs
5ecf2f4a2f5c6627d3d7c74d4ef6cf83e13dea139944dd2962e381872a766bd4  crates/pet-types/baseline/contracts-semantic-baseline.json
1ef71db0022288266d31eff090ffbafa86b75242185d3d641cfc203426d59c8b  crates/pet-types/src/contracts/ipc.rs
```

- 上面这组 `path:sha256` 按路径排序拼接后的聚合指纹：
  `sha256 = 3157b3814ccf281a0b6ee4f13267f4a02d2a4e91eea3642ace0e7e56324ec9e0`
  （复算方式：`sha256("".join(f"{path}:{sha256(file)}\n" for path in sorted(paths)))`，不含 target/ 与生成临时目录）

- **引擎二进制（本批源码重编，rustfmt 之后重编的最终版）**：
  - `D:/dsh-pet-4.5/worktrees/harness-4.5/target/release/pet-harness.exe`
    sha256 = `3b91680ba526e2818783d87efd590504b0a9d5c0e9fd544c9a321b52b3f66dfb`
    —— 这是 eval driver 的默认 `--harness-bin`（`real_panel_c4/run_ab.py:799-800`），也是 `engine-sha.txt` 要的那个值：
    live 跑用 `--expect-sha 3b91680b…`，或把这一串写进 `<out>/engine-sha.txt`。
  - `D:/dsh-pet-4.5/worktrees/harness-4.5/target/debug/pet-harness.exe`
    sha256 = `c79f2f986315b721fc2b85a660e6b559c6c46cd37cf02db4a681147722432809`
    —— `cargo test` 的 `CARGO_BIN_EXE_pet-harness`（产物核验子进程）与 `serve --stdio` 走的就是这个，
    §3.2 最后一次 `--test h0_cont` 跑的就是它。
  - 施工期间用于判定的独立 target 副本
    `D:/dsh-pet-4.5/scratch-recover/target-goal-review/debug/pet-harness.exe`
    sha256 = `563977f7c7b5aea9362993c94426f5862c81e51a24918b4dc8580981b5bc7347`
    （同源码、不同构建目录，故与上面两个不同；本批所有红绿都出自这棵树）
- 未提交：H 无 commit（`git rev-parse HEAD` 报 `unknown revision`，工作树无初始提交），所以没有 commit sha；
  上面逐文件哈希 + 二进制哈希就是本批的可核对指纹。
