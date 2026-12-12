# H Responses 标准门收尾：文案折行缩进 + fmt

## 结论

1. `text_hygiene` 的 9 条失败全部在 `crates/pet-providers/src/responses.rs`，已按该文件既有的 `\` 续行风格消除；九个句子逐字未改，只是中间那串填充空格（或 ` \n` + 缩进）变成一个空格。
2. `cargo fmt` 只动了本批 5 个文件、21 处，其余 `.rs` 一个字节没碰。
3. 五道门全绿：workspace 测试 3316 passed / 0 failed、clippy、`fmt --check`、`xtask check` 退出码均为 0。
4. 新 release 字节 **`75bc3124865a3f88516e4602363b18491a83accd0f5370e87144abfb3858958f`**（30480896 字节）；`target/release/pet-harness.exe` 与 `target/release/deps/pet_harness.exe` 是同一条硬链接，标准路径已是新字节。
5. 未提交；没有杀任何进程（本轮 `target/release/pet-harness.exe` 未被占用，不需要固定副本绕行，固定副本仍另存一份以便复核）。

## 1. 失败基线

来自 `scratch-recover/kimi-final-h-fix10/`（上一轮的日志与 diff）：

| 门 | 基线 | 证据 |
|---|---|---|
| `cargo test --workspace --no-fail-fast` | 1 个 target 失败：`-p pet-harness --test text_hygiene`，`EXIT=101` | `cargo-test-nofailfast.log` |
| `cargo fmt --all --check` | 5 个文件 21 处 diff | `cargo-fmt.log` |
| `cargo clippy … -D warnings` | 已绿（`EXIT=0`） | `cargo-clippy.log` |
| `cargo run -p xtask -- check` | 已绿（`EXIT=0`，`PASS: no drift found`） | `xtask-check.log` |

`text_hygiene` 报的 9 条与任务描述一致（行号为改动前）：

```
crates/pet-providers/src/responses.rs:1358  "call_id {call_id:?} is announced at output item {index}      …      but first appeared at {key}"
crates/pet-providers/src/responses.rs:1364  "a repeated announcement of call_id {call_id:?} carries      …      no output_index; …"
crates/pet-providers/src/responses.rs:1375  "call_id {call_id:?} is stated as {stated_name:?} and then as      …      {wire_name:?}"
crates/pet-providers/src/responses.rs:1416  "a function_call announcement carries no output_index; the call \n      …      cannot be placed without guessing"
crates/pet-providers/src/responses.rs:1511  "text for item {item_id:?} arrived at output item {index}, but the item      …      was announced at {booked}"
crates/pet-providers/src/responses.rs:1520  "text names item {item_id:?} at output item {index}, which belongs to      …      {other:?}"
crates/pet-providers/src/responses.rs:1558  "arguments for output item {index} name call_id {call_id:?}, but that \n      …      item is {stated:?} (Responses protocol)"
crates/pet-providers/src/responses.rs:1564  "arguments arrived for output item {index}, which this response never \n      …      announced as a function call"
crates/pet-providers/src/responses.rs:1579  "more than one announced call carries call_id {call_id:?}; an argument \n      …      fragment cannot be attached without guessing"
```

两类缺陷：5 条是把折行后的字面量直接接成一行，源里的缩进留在文本中；4 条（1416 / 1558 / 1564 / 1579）是被换成了 ` \n` + 缩进，即真实换行符后面跟着 25–33 个空格。

## 2. 改法（9 条，逐条）

只用该文件已有的写法：句末留一个空格、`\` 收行，下一行缩进到与引号内首个字符对齐。Rust 的续行转义会同时去掉换行与下一行的前导空白，所以最终文本是"一个空格连接的一句"。

| 改前 | 改后 | 现在发出的文本 |
|---|---|---|
| 1358 | 1363 | `call_id {call_id:?} is announced at output item {index} but first appeared at {key}` |
| 1364 | 1370 | `a repeated announcement of call_id {call_id:?} carries no output_index; the two statements cannot be reconciled` |
| 1375 | 1380 | `call_id {call_id:?} is stated as {stated_name:?} and then as {wire_name:?}` |
| 1416 | 1422 | `a function_call announcement carries no output_index; the call cannot be placed without guessing` |
| 1511 | 1517 | `text for item {item_id:?} arrived at output item {index}, but the item was announced at {booked}` |
| 1520 | 1527 | `text names item {item_id:?} at output item {index}, which belongs to {other:?}` |
| 1558 | 1566 | `arguments for output item {index} name call_id {call_id:?}, but that item is {stated:?} (Responses protocol)` |
| 1564 | 1573 | `arguments arrived for output item {index}, which this response never announced as a function call` |
| 1579 | 1589 | `more than one announced call carries call_id {call_id:?}; an argument fragment cannot be attached without guessing` |

上表第三列不是手抄的，是从改后的源文件里按续行规则还原出来的（脚本逐条断言"行尾是 `\`"），所以它同时是"文案未变"的证据：九句话的词序、标点、占位符与改动前逐字一致，差别只在填充空格消失。

这 4 条 ` \n` 的写法本来就是折行事故的残留（原意是 `\` 续行、一句话），改成 `\` 后续，文本从"一句 + 换行 + 空格"变成"一句"，没有引入新词，也没有删掉任何词。

可复核物（都在 `D:/dsh-pet-4.5/scratch-recover/kimi-final-h-fix10/`）：`responses.rs.before`（改前原件）、`fix_wrapped_literals.py`（本次只做这 9 处替换的脚本，每处 `subn` 断言命中 1 次）。

## 3. fmt：只格式化本批 5 个文件（21 处）

| 文件 | 处数 | 性质 |
|---|---|---|
| `crates/pet-harness/src/provider_factory.rs` | 1 | `let built = match …` 的缩进重排 |
| `crates/pet-harness/tests/cli_no_backend.rs` | 2 | `try_wait()` 方法链断行、`assert_eq!` 三个参数换行 |
| `crates/pet-harness/tests/config_service.rs` | 1 | `!responses.iter().any(…)` 的断行 |
| `crates/pet-providers/src/responses.rs` | 6 | 四处 `object.keys().all(…)` 谓词链断法、两处条件合并（`if !wire_name…`、`if let (Some(index), Some(id))`） |
| `crates/pet-providers/tests/responses_wire.rs` | 11 | `assert!` 参数换行、构造器折行 |

用 `rustfmt --edition 2021` 直接点名这 5 个文件，没有跑 `cargo fmt`，因此不存在"顺手格式化别处"的可能。改动后 `find crates xtask -name '*.rs' -newermt '05:00'` 只列出这 5 个文件。

`responses.rs` 最终的净 diff 共 14 段：5 段纯 fmt（1085 / 1131 / 1148 / 1163 / 1444），9 段各含一条 §2 的文案；其中 1375 那段同时带了一处 fmt 的条件合并。

## 4. 换行风格：这 5 个文件由 CRLF 变成 LF（需要知道的一点）

这 5 个文件原本是 CRLF；rustfmt 1.9 的默认 `newline_style` 是 Unix，写盘时把整文件转成 LF（`responses.rs` 108859 → 106416 字节，行数 2427 → 2438）。

- 仓库现状本身就是混的：194 个 `.rs` 是 LF，27 个是 CRLF；最近被改过的文件（`pet-harness/src/main.rs`、`config_service.rs`、`pet-providers/src/auth.rs`、`pet-loop/*`）全部是 LF，所以这次转换与当前工作风格一致。
- 两道相关门都不看换行风格：`cargo fmt --all --check` 对纯 CRLF 的既有文件同样判绿（例如 `crates/pet-harness/src/lib.rs` 仍是 CRLF 且 check 通过），`text_hygiene` 用 `str::lines()`（会剥掉 `\r`）。
- 代价是：如果按"最小 diff"审阅，这 5 个文件会呈现整文件变更。要保留 CRLF 原貌，把这 5 个文件转回 CRLF 即可，门仍然绿；但下一次任何人跑 `cargo fmt`（写模式）都会再转回 LF。

没有改的 CRLF 文件（含 27 个里的其余 22 个）一个都没碰。

## 5. 门禁结果（本轮，全部在本机实跑）

| 命令 | 退出码 | 关键数字 / 输出 |
|---|---|---|
| `cargo test -p pet-harness --test text_hygiene` | **0** | 2 passed / 0 failed（改前 1 failed，报 9 条） |
| `cargo test -p pet-providers` | **0** | 19 个测试二进制，445 passed / 0 failed（`responses_wire` 72 条全绿） |
| `cargo test -p pet-harness --test h0_w21_responses` | **0** | 3 passed / 0 failed |
| `cargo test -p pet-harness --test provider_capabilities` | **0** | 7 passed / 0 failed |
| `cargo test --workspace --no-fail-fast` | **0** | 257 个测试二进制：3316 passed / 0 failed / 4 ignored |
| `cargo clippy --workspace --all-targets --locked -- -D warnings` | **0** | 无 warning |
| `cargo fmt --all --check` | **0** | 输出为空（零 diff） |
| `cargo run --locked -p xtask -- check --root … --petcore …` | **0** | `11 contracts, 88 fixture files in 12 categories, 15 generated files` / `PASS: no drift found` |
| `cargo build --release --locked -p pet-harness --bin pet-harness` | **0** | `Finished release profile in 1m 12s` |

日志：`scratch-recover/kimi-final-h-fix10/` 下的 `test-workspace.log`、`focused-providers.log`、`clippy-workspace.log`、`fmt-check.log`、`xtask-check-new.log`、`release-build.log`。

## 6. 新字节

| 项 | 值 |
|---|---|
| 路径 | `D:/dsh-pet-4.5/worktrees/harness-4.5/target/release/pet-harness.exe` |
| sha256 | **`75bc3124865a3f88516e4602363b18491a83accd0f5370e87144abfb3858958f`** |
| 大小 / 时间 | 30480896 字节，2026-12-10 05:29 |
| 同字节 | `target/release/deps/pet_harness.exe`（硬链接，sha 与 mtime 相同） |
| 自述 | `pet-harness version` → `{"name":"pet-harness","target":"x86_64-windows","version":"0.1.0"}` |
| 固定副本 | `D:/dsh-pet-4.5/scratch-recover/kimi-final-h-fix10/pet-harness-responses-hygiene.exe`（同一 sha） |
| 上一轮字节 | `6cffecbe5f3e76dd01140f218ce01481bd762d4cfa31dfbf10a2045d2e4ab3a1`（fix10，已被替换） |

`target/release/pet-harness.exe` 本轮没有被占用（`tasklist` 无 `pet-harness.exe`），release 构建直接成功，标准路径与 `deps` 同步为同一硬链接，旧报告里"标准路径落后"的问题本轮不存在。

## 7. 边界与未做

1. **未提交**：仓库没有 commit，按指示不提交；`git add` 也没做。
2. **协议语义零改动**：只动字符串字面量的折行与 rustfmt 折行，`refuse(...)` 的判定、参数、顺序全部未变；`responses_wire` 72 条既有断言未改一字。
3. **没跑真实上游**：本批不涉及协议行为，未申请 key、未发请求。
4. **换行风格见 §4**：如果要求这 5 个文件保持 CRLF 原貌，转回即可，门不受影响。
5. 上一轮报告里"`target/release` 被桌面助手占用"的状态本轮已解除；如果之后又有进程占用，新字节仍可从 §6 的固定副本取用。
