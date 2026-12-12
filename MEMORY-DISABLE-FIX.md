# MEMORY-DISABLE-FIX — 关闭「对话记忆」必须同时关掉引擎侧注入

日期：2026-12-10
范围：Harness `D:/dsh-pet-4.5/worktrees/harness-4.5`（H）与产品树 `D:/dsh-pet-wt-main`（P）

## 1. 结论

用户既有的 `chat_memory_enabled` 现在是一条**启动事实**：产品把它翻译成
`pet-harness --memory off`，引擎在关闭时**不挂 memory source**，system 里因此没有
`## What you were told before (memory)` 段；开启或缺键（旧连接）时不带参数，行为与改动前
一致。开关在会话中途翻转后，下一个回合会换一条连接，新的启动声明才生效。

没有新增设置键、设置行或配置文件字段：唯一来源仍是 `chat_memory_enabled`。

## 2. 根因

改动前 P 只用 `chat_memory_enabled` 门控 `pet/assistant/harness_context.py` 里的产品侧
段（角色命中 / 纪要），而 H 在 `Harness::build_runner` 里**无条件**调用
`.with_memory_source(...)`。引擎从同一个 store 读 user / workspace / persona 三域并注入
system，所以关掉开关后模型仍然“记得”用户事实——产品侧少了一段，引擎侧照旧。

GPT 的上一轮尝试没有形成结果；本次按同一条用户可见契约重做，并把两态、重连、短期上下文
都落成机器测试。

## 3. CLI 契约

`pet-harness serve|run ... [--memory on|off]`

| 声明 | 行为 |
|---|---|
| 不带 `--memory` | **开**（旧连接 / 旧 argv 默认） |
| `--memory on` | 开 |
| `--memory off` | 不挂 memory source；system 无 memory 段 |
| `--memory`（无值） | 拒绝：`--memory needs a value: on|off` |
| 其它值 | 拒绝，不四舍五入到默认 |

严格解析与 `--auth-mode` 同一口径：读不懂的拼写必须看见拒绝，不能静默当成开或关。

## 4. 改动

### H — `D:/dsh-pet-4.5/worktrees/harness-4.5`

`crates/pet-loop/src/runner/turn.rs` **不需要改**：`TurnRunner.memory` 本来就是
`Option<Arc<dyn MemorySource>>`，`None` 时 `memory_section()` 与
`record_memory_injection()` 都在入口提前返回；无条件挂 source 的唯一位置是
`pet-harness/src/lib.rs` 的 `build_runner`。

| 文件 | 改了什么 | 为什么 |
|---|---|---|
| `crates/pet-harness/src/lib.rs` | `HarnessConfig` 新增 `memory_enabled: bool`，默认 `true`；`build_runner` 只在为真时 `.with_memory_source(...)` | 关闭时根本不接 memory source，而不是挂一个“空记忆”的 source；system 段的缺失由既有 `memory_section()` 的 `None` 分支自然产生 |
| `crates/pet-harness/src/main.rs` | 新增 `memory_switch(args)`，`build_config` 写入 `config.memory_enabled`；`serve` 用法与帮助增加 `[--memory on|off]` | 启动参数是唯一入口，`run` 也经过 `build_config`，因此两种命令同一语义 |
| `crates/pet-harness/tests/h0_w16_d5b_memory_turn.rs` | 新增 `fixture_without_memory` / `build_fixture_with_memory` 与端到端用例 `memory_off_withholds_the_section_but_keeps_the_conversation` | 真实 `Harness` + store + 两轮提交：第一轮 system 无记忆正文、无 memory 标题；第二轮仍能看到第一轮的用户消息与助手答复 |

### P — `D:/dsh-pet-wt-main`

| 文件 | 改了什么 | 为什么 |
|---|---|---|
| `pet/assistant/harness_session.py` | 新增 `MEMORY_FLAG`、`memory_args(config)`；`__init__` 在显式 argv 未点名 `--memory` 时按配置追加；`apply_capability_policy` 把记忆态纳入换代判据并在换代时重算 argv | 开关是 `serve` 的启动事实，改配置不会自己生效；只改产品上下文会让引擎继续按旧态注入 |
| `tests/test_assistant_memory_switch.py` | 新增 4 条用例：两态 argv、显式连接声明优先、翻转后换连接、关闭时保留短期历史 | 三条要求（两态 / 重连 / 短期上下文）各自有机器判据 |

关键行：

- `pet/assistant/harness_session.py:659` `MEMORY_FLAG`
- `pet/assistant/harness_session.py:664` `memory_args`
- `pet/assistant/harness_session.py:2718` 显式 argv 是否点名 `--memory`
- `pet/assistant/harness_session.py:2721` `_args_before_memory`
- `pet/assistant/harness_session.py:2882` `memory_changed`
- `crates/pet-harness/src/lib.rs:158` `memory_enabled`
- `crates/pet-harness/src/lib.rs:1245` 条件接线
- `crates/pet-harness/src/main.rs:403` `memory_switch`
- `crates/pet-harness/src/main.rs:622` 写入配置

### 行为矩阵

| `chat_memory_enabled` | 产品 argv | H memory source | system memory 段 | 短期历史 |
|---|---|---|---|---|
| `true` / 缺键 | 无 `--memory`（旧 argv 逐字节不变） | 挂 | 有（有可注入行时） | 保留 |
| `false` | `--memory off` | 不挂 | 无 | 保留 |
| 会话中 false → true | 下一回合换连接，去掉 `--memory off` | 挂 | 恢复 | 保留 |
| 显式 argv 写了 `--memory on/off` | 原样保留，不叠第二次 | 按 argv | 按 argv | 保留 |

## 5. 验证

所有命令均在 `D:/dsh-pet-4.5/worktrees/harness-4.5` 或 `D:/dsh-pet-wt-main` 本地执行，
没有发出真实 provider 请求（H 端到端用例使用 `ScriptedProvider`）。

### H

```text
CARGO_TARGET_DIR=target-memfix cargo test -p pet-harness --test h0_w16_d5b_memory_turn
  -> 8 passed; 0 failed

CARGO_TARGET_DIR=target-memfix cargo test -p pet-harness --bin pet-harness
  -> 41 passed; 0 failed
     （含 the_memory_switch_is_a_launch_fact_with_on_as_the_unstated_default、
       the_help_lists_the_memory_switch_it_accepts）

CARGO_TARGET_DIR=target-memfix cargo test -p pet-providers
  -> exit 0（末尾 provider wire suite 14 passed）

CARGO_TARGET_DIR=target-memfix cargo test -p pet-loop
  -> 165 passed; 0 failed；doc-tests 0
```

### P

```text
PET_HARNESS_BIN=.../target-memfix/debug/pet-harness.exe \
python -m pytest tests/test_assistant_memory_switch.py -q
  -> 4 passed

PET_HARNESS_BIN=... \
python -m pytest tests/test_assistant_harness_capability_policy.py \
                 tests/test_assistant_context_provenance.py -q
  -> 25 passed

PET_HARNESS_BIN=... \
python -m pytest tests/test_harness_connection_single_source.py \
                 tests/test_harness_model_limits.py \
                 tests/test_assistant_harness_config_wire.py \
                 tests/test_assistant_harness_wiring.py \
                 tests/test_assistant_harness_exec_tier.py \
                 tests/test_assistant_harness_host_tools.py -q
  -> 116 passed

python -m ruff check pet/ tests/
  -> All checks passed!
```

### 格式

```text
rustfmt --edition 2021 --check \
  crates/pet-harness/src/lib.rs \
  crates/pet-harness/src/main.rs \
  crates/pet-harness/tests/h0_w16_d5b_memory_turn.rs
  -> exit 0
```

`cargo fmt --all -- --check` 仍会在**未改动的** `crates/pet-harness/src/memory_read.rs`
报既有格式差异；本批没有动那个文件，也没有替它做无关格式化。

## 6. 新二进制

原 `target/debug/pet-harness.exe` 被另一个正在运行的 pytest 进程占用（其 supervisor
仍持有该文件）；为不打断那条在途测试，本批在独立 target 目录重建，没有清理或终止它。

```text
路径: D:/dsh-pet-4.5/worktrees/harness-4.5/target-memfix/debug/pet-harness.exe
大小: 45,370,880 bytes
构建: 2026-12-10 09:02:57
SHA-256: f05cc2d8b1d3c20a12942e8d0b535c8d39a7d0e6e5290d1ede281187c0a976c4
version: {"name":"pet-harness","version":"0.1.0","target":"x86_64-windows"}
```

同一源码的重复链接可能因 PE 头/链接时间在字节层面不同；上表是本轮最终实际用于 P 聚焦
测试的那一份。

## 7. 边界与未做

- **未提交**：H 工作树没有可用的 git 基线（整树未跟踪），P 只改了上述两个文件；没有
  commit / push / PR / 远端动作。
- **未跑全量 P**：只跑了 memory / provider / connection / turn 相关聚焦批次；全量套件
  按仓库纪律需走 `scripts/ci_shards.py`，未在本批执行。
- **未发真实 provider 请求**：memory 段的存在/缺失由 H 的 scripted provider 端到端用例
  与 P 的 argv 用例证明；“真实模型看见了什么”不在本批证据里。
- **显式 argv 是最高优先**：如果用户在 `assistant_harness_args` 里自己写了
  `--memory on|off`，产品不覆盖它；没写时设置仍然生效。
- **打包未更新**：`target-memfix` 是本地 debug 构建，未生成 installer / 包清单，也未改
  发布版本号。
- **共享 stdio 连接**：若同一个 store 根上还有另一个持有者，换连接会按既有 supervisor
  引用计数规则处理；本批的真进程用例是单持有者形态。

## 8. 整洁度自检

- **单一事实源**：配置键的唯一读取仍是 `harness_context.history_memory_enabled`；
  `harness_session.memory_args` 只做“值 → argv”的翻译，H `memory_switch` 只做
  “argv → bool”的解析。没有第二份默认值。
- **没有新增设置行/键**：`pet/config.py`、设置页、`harness.connections` 文档均未改。
- **没有死参数/死分支**：`memory_args` 的 `explicit` 参数已在重构中删掉，显式 argv 的
  判据只留在 `HarnessAssistant.__init__` 一处。
- **注释与行为同步**：`build_runner` 上原来“a deployment with no memory simply gets no
  section”的注释改成说明 `--memory off` 是主动关闭；`HarnessConfig.memory_enabled` 与
  CLI 帮助都写明“缺省开、关闭时无段”。
- **刻意留下**：`crates/pet-harness/src/memory_read.rs` 的既有 rustfmt 漂移没有顺手修；
  它与本批行为无关，避免把无关格式化混进变更。
