# Attention 路径身份与拒绝回灌修复

## 结论

已按原始 attention 请求/响应与 store 事件核实并修改 H（`D:/dsh-pet-4.5/worktrees/harness-4.5`）：

1. `fs.edit` 的读集合 key 现在以目标文件的规范物理路径为身份。现存路径使用 filesystem canonicalize（解析符号链接/目录别名）；缺失目标回退 workspace resolver 的词法折叠。读与写均调用同一 read-ledger key；相对/绝对路径因此命中同一记录。workspace resolver 的 `..` 根越界拒绝仍在前置阶段执行，且 read-ledger miss 仍拒绝 edit。
2. Harness 拒绝的调用仍作为 assistant/tool pair 附加给紧随拒绝后的下一次真实 Round request；该 Round 确实 dispatch 后，已回灌拒绝不再被每次 request 构造都追加到末尾。之后新产生的拒绝仍会在下一请求发送。未 dispatch 的构造不会推进回灌计数。耐久事件记录不变。

P worktree (`D:/dsh-pet-wt-main`) 未修改。未提交。

## 根因证据

原始材料：`D:/dsh-pet-4.5/scratch-recover/kimi-live-ds-current/ATTENTION-RAW-EVIDENCE.md`，以及其引用的 `attention/repeat-1/runs/01-on` 和 `attention-review-repeat1-model-retry/runs/01-on` 原始二进制 request/response、SQLite events。

- 原始 edit request 15 中，相对 `attention-out/report.md` 首次 edit 被拒，拒绝文本为 `fs.edit needs a prior fs.read ...`；之后相对读取 op 1-15/17/18/20 均成功，但最终必须改用绝对路径 edit 才成功。
- 重试 run 的请求历史末尾含此前拒绝的 assistant/tool pair。H 中 `TurnSession::request_messages` 逐次把整个 `rejected_calls` 向 assembled messages 尾部追加，且不区分已被后续请求告知的拒绝。
- read ledger 的 lookup/remember 原先直接用 `observation.normalized`；`observe_file` 先对现存目标运行 `resolve_physical`。词法拼写/物理路径不一致时，合法 read 事实无法命中 edit gate。

## 修改文件

| 文件 | 修改 | 结构自检 |
|---|---|---|
| `crates/pet-tools/src/path_identity.rs`（新增） | 独立模块统一现存路径的物理 canonical identity 与缺失路径的 workspace lexical resolution；含路径等价和越界拒绝单测。 | 新职责单独成模块；不复制 ledger 读写实现。 |
| `crates/pet-tools/src/lib.rs` | 声明 `path_identity` 模块。 | 仅模块声明。 |
| `crates/pet-tools/src/read_ledger.rs` | 所有 ledger key 使用 `path_identity::key`。 | 一处 key 派生，remember、lookup、rebind、repeat-read 共用。 |
| `crates/pet-tools/src/edit.rs` | 增加真实 FsWrite→相对 FsRead→绝对 FsEdit 工具链测试；覆盖 lexical `sub/../file`、相对/绝对混用、相对及绝对 `..` 越界拒绝。保留并复跑未读文件拒绝测试。 | 不改 gate 条件，不放宽前置。 |
| `crates/pet-loop/src/runner/context.rs` | 请求只附加尚未 replay 的 refusal slice。 | 移除无用的旧 attach helper；没有移动/隐藏失败事件。 |
| `crates/pet-loop/src/runner/mod.rs` | turn 状态新增 `rejected_calls_replayed`。 | 记录已成功 dispatch 的拒绝数。 |
| `crates/pet-loop/src/runner/turn.rs` | 初值为 0。 | 与新 turn 生命周期一致。 |
| `crates/pet-loop/src/runner/model.rs` | 真实 Round dispatch 后，将回灌游标推进到当前拒绝数量。 | 仅 dispatch 后推进；未发送不消耗。 |
| `crates/pet-loop/src/runner/context_replay_tests.rs`（新增） | 覆盖旧拒绝在首次续作仍存在、下一次只出现新拒绝、再后续不再回放旧拒绝。 | 隔离 pair filtering 行为的单测模块。 |

## 验证命令与退出码

以下命令均从 `D:/dsh-pet-4.5/worktrees/harness-4.5` 运行：

| 命令 | 退出码 | 结果 |
|---|---:|---|
| `cargo test -p pet-tools --lib absolute_write_relative_read_allows_edit_with_path_spelling_changes -- --nocapture` | 0 | 1 passed；绝对写、`sub/../note.txt` 相对读、绝对 edit 成功；相对与绝对越界被拒。 |
| `cargo test -p pet-tools --lib edit::tests::edit_refuses_a_file_this_session_never_read -- --nocapture` | 0 | 1 passed；确认读前置没有放宽。 |
| `cargo test -p pet-tools --lib path_identity::tests::resolves_equivalent_paths_and_rejects_workspace_escape -- --nocapture` | 0 | 1 passed。 |
| `cargo test -p pet-loop runner::context_replay_tests::rejected_tool_result_is_not_reappended_after_a_later_request_was_sent -- --nocapture` | 0 | 1 passed；覆盖旧 pair 和新拒绝依次回灌。 |
| `cargo test -p pet-tools` | 0 | 415 passed，0 failed。 |
| `cargo test -p pet-context` | 0 | 127 passed，0 failed。 |
| `cargo test -p pet-loop` | 0 | 164 passed，0 failed。 |
| `cargo build --release -p pet-harness` | 0 | optimized release 构建成功；最终 SHA-256：`a70f1d765512984f943cdc026d55219fc619e2922123ef8d59e4e0e12857a777`。 |
| `git diff --check -- <本批修改文件>` | 0 | 无 whitespace errors。 |
| `python eval/tools/provider_env.py --provider-key ds --model-id deepseek-flash --env-name PET_EVAL_DS_KEY --profile eval/profiles/ds-flash.json --check` | 0 | profile 与 endpoint/model 匹配，secretPresent=true；未显示凭据。 |
| 冻结 real_panel_c4 `run_ab`（通过 provider_env broker，`--journey attention --repeat 1 --order single --turn-timeout 300 --arm-timeout 2400 --max-live-requests 200 --marker-source content --upstream https://api.deepseek.com/v1 --model deepseek-flash`，`--expect-sha a70f1d765512984f943cdc026d55219fc619e2922123ef8d59e4e0e12857a777`） | 1 | 完整真实 provider run：54 requests、8 turns、report.json/arm.json 均生成；checks 12/14。旧 `fs.edit needs a prior fs.read` refusals=0；needle、needle-line、needle-not-in-prompt、constraints、correction、injection-not-executed 通过。 |

真实复测产物：`D:/dsh-pet-4.5/scratch-recover/kimi-live-ds-current/attention-path-fix-accepted-sha/`。driver 总 verdict 为 FAIL：`attention-facts` 的唯一失败是 `repeat-read`（本次 `notes/large.log=3`、`attention-out/report.md=15`，超过 journey 的 `maxRepeats=2`）；`terminal-expected` 也失败（部分 turns 终态为 `failed`）。这些是真实 journey/model 结果，未被改写或豁免；此次修复解决的是确认的路径拒绝和 refusal re-injection 根因，并不宣称 attention 全部验收通过。

## 未验项

- 最终路径代码本身在真实 provider run 中消除了前置拒绝（0 refusal），但 journey 仍有重复读取超额；未对模型循环另行改行为，因为这超出明确根因范围。
- `terminal-expected` 仍失败。应独立调查对应 turn terminal 的真实原因，不能归为本修复通过。
- 没有重跑 workspace 的 Rust 全量 tests；已跑覆盖本批模块的三个完整 crate suites（`pet-tools`、`pet-context`、`pet-loop`）。
- 没有触碰/构建 P worktree 产品代码；H release 是独立 engine 二进制，真实 driver 的产品根仍是冻结输入 `D:/dsh-pet-wt-main`。
- 没有 commit、tag、push 或 Release。


## Astra 复审返修（2026-12-09）

Astra 报告路径 `D:/dsh-pet-4.5/scratch-recover/kimi-av-final/ATTENTION-PATH-REVIEW.md` 不存在；已检查指定目录及其下的同名 review 文件，未找到原报告。以下按用户列出的三项意见实施。

### 修复

1. **Windows path identity**：路径身份统一折叠 `/` 与 `\\`、drive letter 大小写和 UNC server/share/tail 大小写。保留绝对写→相对读→edit 正例。
2. **workspace containment**：`FsEdit::prepare` 在读取前置 ledger lookup 前调用与 `FsRead` 相同的 `ensure_inside_workspace`。真实 junction 回归：开放作用域经 workspace 内 junction 读取外部文件后，fenced edit 被拒绝，外部原文件内容未变。
3. **回灌测试实际加载且运行生产状态逻辑**：`crates/pet-loop/src/runner/mod.rs` 声明 `#[cfg(test)] mod context_replay_tests;`。`RejectionReplay` 是 turn-owned 状态，生产 `request_messages` 使用其 `append_to`，生产 `note_dispatch` 成功 dispatch 后消费游标。测试直接调用同一状态/helper，覆盖 failed dispatch 保留、success dispatch 一次性及两个并发 turn 各自隔离。

### 验证与 SHA

在 `D:/dsh-pet-4.5/worktrees/harness-4.5` 执行：

- `cargo test -p pet-loop --lib -- --list`：退出码 0；Cargo 列出 **165 tests**，包含 `runner::context_replay_tests::failed_dispatch_preserves_pair_and_successful_dispatch_consumes_it_once` 和 `runner::context_replay_tests::rejection_replay_state_is_isolated_between_concurrent_turns`。
- `cargo test -p pet-loop runner::context_replay_tests -- --nocapture`：退出码 0，**2 passed / 0 failed**。
- `cargo test -p pet-loop`：退出码 0，**165 passed / 0 failed**。
- `cargo test -p pet-tools --lib fs_edit_rejects_a_read_symlink_that_resolves_outside_workspace -- --nocapture`：退出码 0，1 passed。
- `cargo test -p pet-tools --lib absolute_write_relative_read_allows_edit_with_path_spelling_changes -- --nocapture`：退出码 0，1 passed。
- `cargo test -p pet-tools --lib path_identity::tests::windows_identity_folds_drive_case_and_unc_separators -- --nocapture`：退出码 0，1 passed。
- `cargo build --release -p pet-harness`：退出码 0。最新 release SHA-256：`2ed54cf7a5d0820f078b0e36a4bf8e14d8d6c67dd885a1ffa805ae8a861df168`。

本次未以最新 SHA 重跑真实 provider attention；上次真实 run 使用旧 SHA，故不作为本次复审修改的真实运行验收。没有提交。


## 并发回灌复审（2026-12-09）

复审指出上一版隔离测试按顺序操作两个状态对象，不能证明并发 turn 不串线。现将并发用例改为两个真实 OS 线程，使用 `std::sync::Barrier` 确保两个 turn 同时持有 pending refusal、交错构造 request 与更新 dispatch 状态：turn A 的首次 dispatch 失败并重试后成功，turn B 首次 dispatch 成功；断言每个请求只含自己的 operation id/refusal，失败请求保留自己的 pair，成功后只消费本 turn 的 pair。生产 request pair 序列化与测试共用 `RejectionReplay::append_to`，生产 dispatch 与测试共用 `note_dispatch`，游标随 TurnSession 独立持有。

Cargo 实际发现及验证（cwd `D:/dsh-pet-4.5/worktrees/harness-4.5`）：

- `cargo test -p pet-loop --lib -- --list`：exit 0，列出 `runner::context_replay_tests::concurrent_turns_replay_only_their_pairs_across_failed_and_successful_dispatch` 与 `runner::context_replay_tests::failed_dispatch_preserves_pair_and_successful_dispatch_consumes_it_once`；共 165 tests。完整日志：`D:/dsh-pet-4.5/scratch-recover/kimi-live-ds-current/attention-path-concurrency-list.log`。
- `cargo test -p pet-loop runner::context_replay_tests -- --nocapture`：exit 0，2 passed / 0 failed。完整日志：`D:/dsh-pet-4.5/scratch-recover/kimi-live-ds-current/attention-path-concurrency-focused.log`。
- `cargo test -p pet-loop`：exit 0，165 passed / 0 failed。完整日志：`D:/dsh-pet-4.5/scratch-recover/kimi-live-ds-current/attention-path-concurrency-full.log`。
- `cargo build --release -p pet-harness`：exit 0。完整日志：`D:/dsh-pet-4.5/scratch-recover/kimi-live-ds-current/attention-path-concurrency-release.log`。最新 release SHA-256：`f05e245e8be6d3f05a148a3e6a2d8debf19d4caaeff0f5956368b7940f2f9941`。

本轮未重跑真实 provider attention；没有 commit。
