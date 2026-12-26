# P1 关闭证据复核

> **历史复核记录。** 当前状态见 [`docs/CURRENT.md`](docs/CURRENT.md)；本文件中的 BLOCKED/CLOSED 只代表该次证据审查，不能替代当前门禁。

## 判定范围

只读核对当前工作树 `D:/dsh-pet-wt-main`、Rust 工作树 `D:/dsh-pet-4.5/worktrees/harness-4.5` 和现存证据。未运行 cargo、pytest、provider 或构建，未做 Git 查询/变更。下述运行结果均为既有日志记录，不是本复核重新执行。状态按**关闭判据是否有充分且可归属的证据**标注，不把通过计数等同于判据覆盖。

## 日志末轮和计数

| 日志 | 用户给定数字 | 日志实际末轮 | 核对 |
|---|---:|---|---|
| `p1-rust-fresh.log` | 1266 通过 | `FULL_WORKSPACE_TEST_EXIT: 0` 前逐个汇总为 1266 passed、0 failed、0 ignored、0 filtered；日志末尾 workspace 测试计数完整。前面有单独的定向 cargo 阶段，不应把各阶段计数重复累加。 | 数字确属标作 `FULL_WORKSPACE` 的末段（:1376–3584，共 156 条 `test result`）；未列出 skip/ignored。标签不是所有 workspace 成员均执行的证明，见 A1。Rust 可见 scripted provider 与 loopback HTTP（`fish_school_provider.rs:830–843`、`x1_acp_images.rs:438–457,918–941`）；无真实远端 provider 或 OS keychain 的验收证据。 |
| `p1-f4-final-tests.log` | 220 通过 | 首轮为 1 failed/219 passed；紧接着“F4 final verification rerun” 为 `220 passed`、pytest exit 0、ruff 全绿、overall exit 0。 | 220 是最终重跑；首次失败没有被隐去。fake keyring/后端替身，不是系统真实 keychain。 |
| `p1-f3-tests.log` | 215+22 通过 | 定向族 `215 passed`/exit 0；架构族 `22 passed`/exit 0；ruff 全绿/exit 0。文件最后一项是 architecture，二者皆成功，不是单次 237 测试运行。 | 两个独立成功阶段；日志不显示 skip/xfail。 |
| `p1-f4-f10-tests.log` | 400+4 通过 | 前轮 `10 failed, 391 passed`，随后 rerun `2 failed, 398 passed`；**最后的 requested pytest suite** 为 `400 passed`，ruff 全绿，related architecture 为 `4 passed`，各 exit 0。 | 最终轮确为 400+4；前期失败明确存在且在最终轮前被修复/重跑。日志不显示最终轮 skip/xfail。不能将早期失败或复跑结果合并成一个总数。 |
| `d4-round3-tests.log` | 111 通过 | 9 个文件共收集 111，完整轮 `111 passed in 32.92s`/exit 0（:9–29）。随后做三组反向消融，再复原并做定向复跑：最终末项为 `5 passed in 6.63s`/exit 0、ruff exit 0（:96–102）。 | 111 是完整轮，不是文件末次 pytest 计数；完整轮和末次复跑均无 skip/xfail。消融故意失败，不是最终源状态。 |

日志位置：`.scratch/harness-audit-fix-20261127-171434/`。`p1-f4-final-tests.log` 末轮日志不是早期 219+1 失败那段；`p1-f4-f10-tests.log` 同理需取结尾而不能引用中段失败。

## 逐项关闭

### F3：BLOCKED

- 当前源码已移除 `ANIM_FILES` / `ACTS` / `_verify_animation_pools` 一类旧符号；`catalog.py` 保留 `CLICKS` 常量，消费者 `click_talk_dialog.py` 仍使用 `catalog.CLICKS`。因此“旧表/校验器已删除”有源码佐证，不能误写成 clicks 也消失。
- `215` 测试命令覆盖 runtime、click-talk、module-level validation、manifest/pack/animation 等相关族，`22` 架构用例和 ruff 均通过；当前 `test_runtime.py::test_catalog_reload_and_real_character_assets` 确实 reload catalog 并检查真实角色目录和分类非空。
- 但约定的核心新关闭判据是：对实际存在角色的 manifest，**每个声明动画都有磁盘文件**；日志命令没有 `tests/test_manifest_coverage.py` / `tests/test_library_manifest.py` 等该语义测试文件，当前源码搜索也未找到声明动画逐个对文件的断言。原硬编码“51 条动画”替代语义未被这组末轮日志证明。缺少该判据对应的实测，不能关闭 F3。

### F4：CLOSED（四态回归口径）

- 代码形状有证据：`pet/secret_store.py` 唯一 `import keyring` 位于惰性 helper；chat 门面引用共用的 `SecretStore`；TTS facade 缓存自己的 store；null/fail/absent、读回失败、no-chat 和 per-store memory 隔离都有测试实现。清除操作现在回读确认；失败 UI 保留输入并明确提示旧凭据可能仍被使用。
- `p1-f4-final-tests.log` 的最终 220 测试族和 architecture 通过，`p1-f4-f10-tests.log` 末轮 400+4 也通过；早先失败记录里，TTS clear 测试曾在 assertion 上与“后端已删除”语义冲突，最终测试源码目前断言清除后后端条目缺失，UI 另有清除失败/成功两条路径测试。末轮通过说明受测替身路径现为绿。
- `4.5-remediation-plan.md:225–234` 的关闭门是四态参数化、no-chat 和 `null` 时实际 UI 失败提示，并不要求调用外部 provider 或 OS keychain。已有失败清单明确列出四态参数化和 `test_null_secret_backend_shows_save_failure`；最终同族运行通过。替身只替换后端/系统边界，不替代代码判定或 Qt UI。`p1-f4-final-tests.log` 没打印 pytest 命令或逐项 node ID，单靠 220 不能恢复精确选择条件；另有 `p1-f4-clear-tests.log:4–16` 的显式命令和 194+22，可对照覆盖族，但不能把它说成最终 220 的命令。现存记录没有真实 OS keychain/no-chat 冻结包/provider 的验收证据，本结论不外推到这些场景。`clear` 从 `None` 改为布尔返回（`pet/tts_secrets.py:38–39`）以便 UI 诚实反馈；现有产品调用方已消费 bool，没有原来的 None 语义断言。

### F10：CLOSED

- 当前 `Config` 初始化归一化 `_clean_dynamic_island_data`，默认 `enabled` 存在；现代设置页直接读 `island_cfg["enabled"]`。本地有“显式 False 保持 False”和新配置默认 True 的具体测试。
- `p1-f4-f10-tests.log` 末轮 `400 passed` 包含上述设置页场景，随后 4 个相关 architecture 测试及 ruff 通过。因此设置页默认值/显式关闭的关闭判据有实测支持。
- 两处 tray 读取的 `False` fallback 只在 `dynamic_island` 配置段缺失或损坏时生效；`Config.__init__` 每次读取后会在写回 `self.data` 前以 `_clean_dynamic_island_data` 归一化补全 `enabled`（`config.py:2748`），`Config.get` 返回该 canonical dict（`:2967–2968`）。设置页、tray 和 `_sync_dynamic_island` 因而消费同一规范值；局部 fallback 不是一条可达的默认真源。末轮测试覆盖显式 False 与新配置 True，且 400 测试/4 architecture 通过。就计划关闭判据而言，F10 CLOSED。

### D4：BLOCKED

- `d4-round3-tests.log:14–29` 的完整轮含 9 个文件，其中含原要求的 5 个文件，111/111 无 skip/xfail；消融复原后还有末次 5 条通过（:96–102，未打印 node ID）。`test_assistant_harness_child_env_e2e.py:71` 的模块级 skipif 不影响本轮判断：完整轮收集并通过全部用例，且反向消融记录指名三条 `test_the_real_child_*` 并命中预期断言。当前 `pet/assistant/harness_session.py` 的 MD5 为 `b8870c91573d2058e95fcf3d767a98d0`，与末轮复原记录相等。
- e2e 记录真实 `pet-harness.exe` PID/PPID、子进程环境块中受管变量缺失、无关值继承、脚本 provider 的一轮终态；角色 key 正例检查产品派生 key 与伪造父值的区别。日志报告二进制为 `D:/dsh-pet-4.5/worktrees/harness-4.5/target/package/release/pet-harness.exe`，mtime 2026-11-27 05:56，早于 11-27 22:13 的该轮测试；这里确有使用已存在 release binary 的记录，不是本轮现构建。
- 这验证的是**真实子进程 + 脚本/mock provider + `_NoRealKeychain`**，不是外网/真实 provider，也不是 OS keychain；日志标题及描述都说明 no real provider/keychain。不得把它宣传为真实模型服务或真实钥匙串端到端。
- 计划的 F-6 登记判据要求把显式 `env=` 保留/删除口径写入 `D:/dsh-pet-4.5/evidence/45/RELEASE-KNOWN-LIMITATIONS-2026-11-14.md` 的“内部技术债”节。当前该文件仍只列其他事项，没有 env= / D4 登记条目。因此即使真子进程回归通过，完整 D4/F-6 关闭判据仍未满足，BLOCKED。

### A1：BLOCKED

- `p1-rust-targeted.log` 确实有 `cargo test -p pet-kernel -p pet-loop -p pet-tools -p pet-types -p pet-harness --no-fail-fast` 的成功总计及 `the_credential_rule_is_one_table ... ok`；还记录 `cargo fmt --all -- --check` 通过。A1 两个核心测试可在当时的输出中找到：单表覆盖 `_APIKEY`、KUBECONFIG 等名称；verify 侧真实 child 环境测试用哨兵检查 secret 名称不会到达子进程。Rust freshness log 后续也记录 `pet-loop` / 其依赖被重编译，以及测试进程的结果。
- 然而被指定的最终 `p1-rust-fresh.log` 中没有运行 `pet-kernel` 的测试 binary，也没有 `the_credential_rule_is_one_table` 的结果；搜索命令仅命中旧的 `p1-rust-targeted.log`。因此不能拿标作 `FULL_WORKSPACE` 的 1266 通过替代 A1 的 kernel 用例。`pet-kernel` 是 Cargo workspace 成员（`Cargo.toml:3–5`），所以不能反推这是一次枚举所有成员的 `cargo test --workspace`；日志末段未打印命令本身。
- 更关键是计划要求先重建 `pet-harness`，并证明二进制 mtime 晚于 A1 `verify.rs` 变更。当前记录中 `verify.rs` mtime 为 2026-11-28 05:04，`target/debug/pet-harness.exe` 为 05:12，但 `p1-rust-fresh.log` 末轮重建输出未证明 `pet-harness` executable 已生成/替换（仅有依赖库编译与测试 binary；`target/package/release/pet-harness.exe` 仍是 11-27）。不得用时间戳本身替代“此日志轮次确实重建了指定 binary”的产物证据。故 A1 虽有较早 targeted log 支持源码测试通过，指定 freshness 轮和 binary 新鲜度关闭证据不齐，BLOCKED。

### A2：BLOCKED

- 当前源码有 `--verify-timeout-ms` 解析/校验，`configure_verifier_timeout` 将值写入唯一 `PET_VERIFIER_TIMEOUT_MS` env；`main.rs:1133–1146` 未指定时清除继承值、使用内建默认，这与计划 `4.5-remediation-plan.md:275–278` 的“env 仍作 CLI 未给时的默认”不一致。当前 `contracts/config.md:10–13` 则说由 pet-loop 内建默认决定。Rust freshness 最终 workspace log 证明三项真实行为用例通过：未指定清理 inherited 值、显式值覆盖 inherited 值、边界/无效值校验；真实 ProcessVerifier 子进程 deadline 用例也通过。freshness 中 `xtask/contracts_gate` 18 项通过，独立 `p1-xtask-check.log` 有 `PASS: no drift found`。
- 但计划的 V4 `config-field-without-reader` 判据要求 **0 findings**，之前新增 gate 原因是识别所有 `HarnessConfig` 无读者 public 字段；freshness 最终 `xtask` 只记录既有 contracts gate，没运行/展示 reader gate。另 `p1-rust-final-targeted.log` 最后的 `cargo test -p pet-loop -p pet-harness -p xtask --no-fail-fast` 在 `Compiling xtask` 后文件即结束，没有测试结果/退出码，且该文件中更早 contracts gate 多次 exit 101。不能把 fmt/clippy 绿或 fresh workspace 总数当 V4/完整 Rust 目标包末轮通过。A2 的字段移除与 timeout 行为有证据，但 V4 与末轮指定验证缺口仍在，BLOCKED。

### A8：CLOSED

- `host.rs` 当前 `pub mcp` 上方解释 MCP/`parse_documents`；`pub document_workers` 上方独立说明 documentWorker/W14-D3 worker 语义，符合改写后的注释归属判据。源码为注释归位，不涉及运行逻辑。
- 用户对 A8 限定为“源码注释 + clippy/fmt 证据”；`p1-rust-final-targeted.log` 末端有 `cargo fmt --all -- --check` exit 0，以及覆盖 `pet-tools`、`pet-harness`、`xtask` 等的 all-targets clippy `-D warnings` exit 0。故按此限定 CLOSED。未把后续没有结束的 cargo test 命令算入 A8。

## 总结状态

| 项 | 状态 | 关键阻塞 |
|---|---|---|
| F3 | **BLOCKED** | 未见 manifest 声明动画逐项文件存在的语义实测 |
| F4 | **CLOSED** | 四态/no-chat/真实 Qt + 替身后端的关闭门已有证据；不代表真实 OS keychain/provider 验收 |
| F10 | **CLOSED** | 配置初始化已统一归一化；显式 False 与默认 True 实测 |
| D4 | **BLOCKED** | 真进程脚本 e2e 通过，但 F-6 发布局限登记缺失；无真实 provider/keychain |
| A1 | **BLOCKED** | 最终 freshness 轮无 kernel 专项测试结果；该轮未证明重建目标 pet-harness binary |
| A2 | **BLOCKED** | 最终 freshness 未运行/证明 V4 reader gate；最后完整目标测试记录不完整 |
| A8 | **CLOSED** | 源码注释位置与 clippy/fmt 证据满足其特定判据 |

## 整洁度自检

本次只新增本复核报告；没有改源码、测试、日志或配置，没有运行测试/构建/Cargo/provider，也未执行 Git 命令。未引入代码重复、字面量或过时注释。