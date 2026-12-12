# 父回合正常完成不再取消排队中的鱼群子任务（FISH-QUEUE-FIX）

## 结论

H（`D:/dsh-pet-4.5/worktrees/harness-4.5`）与 P（`D:/dsh-pet-wt-main`）都已修改，未提交。

- 父回合**正常完成**时，仍处于 `queued` 的 `detached`（鱼群后台）子任务不再被记成"没开始就取消"：
  它留在原队列位置，等运行中的同僚空出名额后由 `admit_next` 真正启动；父回合因此继续持有
  该回合的预算池与状态（`end_turn.kept = true`）。
- 只有**用户 Stop / 取消**才排空队列；Stop 仍然连同运行中的 detached 一起收走。
- 未 detach 的普通子任务保持旧默认 `CancelRemaining`（正常结束取消剩余），因为后台授权只能
  来自用户开启鱼群；不把普通排队项擅自转成后台任务。
- `task.list` / `task.read` 的子任务行新增可选 `detached` 布尔；P 据此把"父回合已收尾但仍在跑/
  排队"的行显示为真实阶段并在行上标「后台」，不再误画成「未回报」。
- 新 release 二进制 SHA-256：`b8f1bfc0211cca910de96ae6d24557df9c07029d9c82f79db44d7944994254e5`。

## 根因

1. `crates/pet-harness/src/harness/settlement.rs:943` 的终态钩子调用
   `TaskService::finish_after_terminal`。该函数只看 `detached && phase == Running`：
   一个还在 `queued` 的 detached child 不产生任何"继续"证据，于是回落到
   `ParentFinish::CancelRemaining`。
2. 即使判定为后台，`TaskService::end_turn` 也无条件 `drain_queue`：排队的 detached child
   在任何 finish 判定之前就被 `cancel_queued` 结算成 `cancelled`（摘要 "had not started"）。
   生产真实次序是 `end_turn` 先跑、终态钩子的 finish 随后异步跑，所以第 1 条甚至来不及生效。
3. `cancel_children_with_reason` 排空整个队列并把 `dispatch_open` 置 false；
   `admit_next` 又在 `parent_finished` 时直接返回——即使队列被保留，也没有任何路径能让它启动。

红灯证据（修改前）：`cargo test -p pet-harness --test fish_school_continuous -- a_parent_finish`

- `a_parent_finish_keeps_a_queued_detached_child_that_starts_on_the_freed_slot`：
  `EndTurnReport { live_children: 1 }`（应为 2），排队项已被取消。
- `a_parent_finish_with_a_full_school_keeps_the_queued_child_in_order`：
  `continued` 只有 2 个运行中的，第 3 个在 `cancelled` 里。
- `a_parent_finish_cancels_the_plain_sibling_but_keeps_the_queued_detached_one`：
  `cancelled` 同时包含普通项和排队的 detached 项。

## 语义与边界

| 情形 | 行为 |
|---|---|
| 父正常完成，有 detached child 在跑 | 保留（旧行为） |
| 父正常完成，有 detached child 还在排队 | **保留在队列**，按 cap 由 `admit_next` 启动（新行为） |
| 父正常完成，普通 child 在跑/排队 | 维持 `CancelRemaining`（旧默认，没有后台授权） |
| 用户 Stop / 取消 | 排空队列、取消全部（含 detached 与排队项），关闭 dispatch |
| 进程重启后遗留 `queued` 行 | 仍计为 `not_started`（队列请求/计划不在 durable 记录里，无法诚实重建；见"未验项"） |
| 父回合结束后再 spawn 新 child | 新错误 `TaskError::ParentFinished`，拒绝（终态回合不再接新活） |

`detached` 只来自 spawn 时写入的 durable 列；不因今天的配置变化重判。用户先关鱼群再让回合结束，
不会杀死已经派出的后台 child——停工作属于 Stop。

## 修改文件

### H（harness）

| 文件 | 修改 |
|---|---|
| `crates/pet-harness/src/tasks/service.rs` | `finish_after_terminal` 改判"任何未终态的 detached child"（含 queued），finish 后调用 `admit_next` 使用被取消同僚腾出的名额；`finish_parent(BackgroundGoal)` 的 `continued` 覆盖 queued；`cancel_children_with_reason` 增加 `close_dispatch`（Stop 关、正常结束不关）并把 `keep` 传给 `drain_queue`；`drain_queue(..., keep)` 保留被 keep 的排队项且保持顺序；`end_turn` 仅在 dispatch 仍开时保留 detached 排队项、其余照旧排空；`admit_next` 不再因 `parent_finished` 拒绝，只拒绝已 Stop 的回合，并在结束后只准入 detached；spawn 增加 `ParentFinished` 拒绝；`tree()` 与 live `child_view` 输出 `detached`；`TaskError::ParentFinished` 及其 Display。 |
| `crates/pet-harness/src/tasks/stored.rs` | durable `child_view` 输出 `detached`（`task.list` 的 `list_item` 保留该字段）。 |
| `crates/pet-harness/src/harness/settlement.rs` | 更正 `settle_child_tasks` 文档：运行中与排队中的 detached child 都继续；Stop 与正常结束是两个函数。 |
| `crates/pet-harness/src/lib.rs` | 更正 `close_child_tasks` 文档（它只服务 Stop/放弃路径，正常结束走 `settle_child_tasks`）。 |
| `crates/pet-types/src/contracts/ipc.rs` | `taskListResult.children[]` 与 `taskReadResult` 增加可选 `detached`（声明源）。 |
| `contracts/ipc.schema.json`、`contracts/schema-manifest.json` | 由 `cargo run -p xtask -- generate` 重新生成。 |
| `crates/pet-types/baseline/contracts-semantic-baseline.json` | 记录本次 ipc 语义修订：`previous=de19b7…`、`new=73aff7…`、`approvedBy: User task: fish-queue fix (queued detached children)`。 |
| `crates/pet-harness/tests/fish_school_continuous.rs` | 新增 4 条回归测试（见下）；rustfmt 归一。 |

### P（product）

| 文件 | 修改 |
|---|---|
| `pet/harness_client/client.py` | `TaskInfo.detached`（从线上 `detached` 读，缺省 False）及其文档。注：该文件在本工作区本就有大量未提交改动，本批只加了这一字段与解析。 |
| `pet/assistant/task_tree.py` | `ChildRow.detached`；`reconcile` 在父回合终态时不再把 detached 的 live 行降级为「未回报」（列表未提到的上一帧行同样处理）；`supplement` 保留结构化行的 detached；行文本对 live/queued 的 detached 行标「后台」；相关文档补规则。 |
| `pet/assistant/task_tree_view.py` | 行右侧状态字对 detached 且 live/queued 的行写「后台」（queued 为「排队中 · 后台」）。 |
| `tests/test_assistant_fish_runtime.py` | 新增 5 条测试：`detached` 解析缺省、普通行仍「未回报」、detached 运行/排队行保留真实阶段、列表缺帧不降级、行上「后台」标记。 |

## 回归测试（H）

`crates/pet-harness/tests/fish_school_continuous.rs` 新增：

1. `a_parent_finish_keeps_a_queued_detached_child_that_starts_on_the_freed_slot`
   —— 生产次序（先 `end_turn` 再 `finish_after_terminal`）；排队项仍在 queued、durable 行 `queued`+
   `detached=true`、`task.list` 同形；名额释放后真的运行并最终 `committed`；最后回合状态被回收。
2. `a_parent_finish_with_a_full_school_keeps_the_queued_child_in_order`
   —— cap=2、两跑一等；结束后队列保留，先结束的那一个释放名额才启动第三个。
3. `a_parent_finish_cancels_the_plain_sibling_but_keeps_the_queued_detached_one`
   —— 唯一运行的是普通 child、排队的是 detached child；普通项被取消（旧默认），腾出的名额启动
   detached 项（正好覆盖根因 1 的 `detached_running` 为空分支）。
4. `a_user_stop_still_cancels_a_queued_detached_child`
   —— 正常结束保留后按 Stop：运行中与排队项都收尾，排队项结果是 `cancelled` 且摘要含
   "had not started"。

## 验证命令与结果

均从 `D:/dsh-pet-4.5/worktrees/harness-4.5` 运行（P 命令从其工作区运行）：

| 命令 | 结果 |
|---|---|
| `cargo test -p pet-harness --test fish_school_continuous -- a_parent_finish` | 退出码 0；**6 passed / 0 failed**（修改前 3 failed） |
| `cargo test -p pet-harness --test fish_school_continuous --test fish_school_batch` | 退出码 0；持续 **36 passed**，批量 **43 passed** |
| `cargo test -p pet-harness --lib tasks::` | 退出码 0；**30 passed**（含 stored 的 list/read 形状） |
| `cargo test -p pet-rpc --test task_list` | 退出码 0；**4 passed** |
| `cargo test -p pet-harness --test contract_conformance` | 退出码 0；**10 passed**（新字段与 schema 一起验证） |
| `cargo run -p xtask -- generate --check` | 退出码 0；`PASS: no drift found`（11 contracts / 88 fixtures / 15 generated files） |
| `rustfmt --edition 2021 --check <本批 Rust 文件>` | 通过 |
| `python -m pytest tests/test_assistant_fish_runtime.py -q`（P） | **29 passed** |
| `python -m pytest tests/test_assistant_task_tree.py tests/test_assistant_harness_task_projection.py -q`（P） | **42 passed** |
| `python -m ruff check pet/assistant/task_tree.py pet/harness_client/client.py tests/test_assistant_fish_runtime.py`（P） | All checks passed |

## 构建与新 SHA

```
cd D:/dsh-pet-4.5/worktrees/harness-4.5
cargo build --release -p pet-harness
sha256sum target/release/pet-harness.exe
```

结果：`b8f1bfc0211cca910de96ae6d24557df9c07029d9c82f79db44d7944994254e5`。
（二进制 mtime 09:06:58，晚于所有本批 Rust 源文件的最大 mtime 08:36:07；基线 JSON 与生成的
contracts 不编入该二进制。）

## 未验项

- **没有真实面板/provider 的端到端回合**：本批是调度策略修复，验证用真实的 `TaskService`+
  store+握手型 runner（`HeldRunner`）钉住事件次序，不依赖 sleep；没有重跑真实 journey。
- **进程重启**：保留的 queued detached 行在重启后仍由 `reconcile_after_restart` 记为
  `not_started`。原因未变：队列里的请求/计划（`QueuedChild`）不在 durable 记录里，重启无法
  诚实重建；这是记录层的边界，不是本 bug 的行为。客户端重连（进程还活着）读 `task.list` 会看到
  `queued`/`running` + `detached:true`。
- **P 工作区本就有大量未提交改动**：本批只触碰上表 4 个文件；没有 commit/tag/push。
- `TaskPort::finish(background)`（`tasks/bridge.rs`）仍直接走 `finish_parent`，不经过
  `finish_after_terminal` 的"空出名额再准入"补充；生产未使用该端口方法，保持原样。

## 结构自检（整洁度）

- 政策只有一个判定点：`finish_after_terminal` 决定是否进入后台分支；`finish_parent` 只描述
  "谁继续、谁取消"；队列的保留集合来自 `queued_detached` 一处。
- 停止与正常结束的差别收敛为一个显式参数 `close_dispatch`，不再靠 reason 文本判断。
- 更正了过期注释：`settlement.rs` 的 `settle_child_tasks`、`lib.rs` 的 `close_child_tasks`
  （它此前声称也服务"turn reaching its terminal"）、`admit_next` 的 "finishing admits nothing"、
  `drain_queue` 的"全部排空"，以及 `cancel_queued` 里把正常结束也叫 "stop" 的摘要。
- 没有为过行数上限压缩相邻代码，没有顺手重构无关路径；schema 从声明源生成，没有手改
  `ipc.schema.json` 的二次实现。
