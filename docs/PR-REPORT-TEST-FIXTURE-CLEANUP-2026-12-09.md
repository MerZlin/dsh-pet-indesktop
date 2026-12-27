# 全量门测试/账目清理（2026-12-09）

范围：`D:/dsh-pet-wt-main`。只改测试与基线，**未改产品行为**，未提交。

> **归档（2026-12-11）**：本报告由仓库根 `TEST-FIXTURE-CLEANUP.md` 移入 `docs/`；
> 索引登记见 `docs/INDEX.md`「PR 报告存档」。**缺：性能分析（无实测数字）**；
> 实机运行记录只到真磁盘 + 真 Harness store，缺 GUI。

前置说明：树内没有 `P-GATE-TRIAGE.md`（`.scratch/final-review/` 下只有 `PLAN-TRIAGE.md`）。本报告按任务描述、父级会话里的分类汇总（fs_move/body_search 归“测试问题”，capability_policy/manifest 归“并行混产”）和 `AGENTS.md` 的变更纪律执行。

## 修改文件说明

本批只动测试与基线，逐项根因见下（①–④）。文件清单：

| 文件 | 改动 | 为什么 |
| --- | --- | --- |
| `tests/test_agent_write.py` | 把只读根嵌套两层，断言源路径确实超过 `AUDIT_ARG_CHARS`，并按「前 120 字 + …」验证审计字段与截断策略本身 | 旧断言在长临时根下必红（源路径被产品审计截断） |
| `tests/test_assistant_harness_body_search.py` | 打开复制库时声明 `--test-retention-seconds`（按库里最老事件年龄 + 1 天余量） | 夹具事件是 2026-12-02，按 7 天留存清扫会被清空；不改产品 7 天口径、不改夹具时间戳（会破坏行摘要） |
| `tests/test_assistant_harness_capability_policy.py` | 只放行精确的 `memory_migration.receipt_path(config.dir)`；其余新增文件一律失败，并对每个文件做密钥明文字节扫描 | 连接时会合法写导入回执，旧「集合完全相等」判据把它误判成泄漏 |
| `tests/product_e2e_baseline.json` / `tests/test_product_e2e_manifest.py` | `--update` 重算基线（216 个文件 / 1583 个用例），同步测试里的「现行规模」句 | 清单漂移已吸收到当前真实清单，否则规模守卫红 |

## 逐项

### ① fs_move 审计：长 tmp 根 + 120 字符截断

**根因。** 产品审计参数摘要 `pet/chat/agent_tools.py:550` 的 `summarize_args` 对超过 `AUDIT_ARG_CHARS = 120` 的字符串保留前 120 字符并追加 `…`（`agent_tools.py:148,557`）。旧用例断言 `record["args"]["source"] == str(source)`：临时根一长，模型提交的绝对源路径被截断，断言失败；根短就绿（本机原用例路径 107 字符，所以本地曾通过）。

**改法（`tests/test_agent_write.py`）。** 用例主动把只读根嵌套两层（`Downloads/d*40/e*40`），先断言源路径确实超过 `AUDIT_ARG_CHARS`，再验证真实审计字段与**截断策略本身**：

- `record["args"]["source"] == str(source)[:120] + "…"`，长度 121；
- 短 target `归档/a.txt` 原样保留；
- 工具结果里仍有解析后的绝对目标路径（`workspace/归档/a.txt`）。

没有取消或放宽产品截断。实测该路径下旧断言必红（181 字符源，记录值为前 120 + `…`）。

### ② body_search：夹具超过 7 天 retention

**根因。** 夹具 `.scratch/goal-fullchain/20261202-091507/runtime/harness-store` 的事件全部是 2026-12-02；harness 默认 `retention_seconds = 604800`（7 天，`crates/pet-rpc/src/limits.rs:100`）。按 12-09 打开时，启动期的留存清扫把 44 条事件全部清掉，`events` 查询为空，用例走到 `pytest.fail('review store contains no searchable probe beyond its preview')`。

**改法（`tests/test_assistant_harness_body_search.py`）。** 打开复制出来的库时显式声明留存窗口：`--test-tools --test-retention-seconds <n>`，`n` 由库里最老 `recorded_at` 的年龄推算（至少 7 天，另留 1 天余量）。产品的 7 天口径不动，也不改写夹具时间戳——直接改 `envelope.recordedAt` 会破坏 mid-log 行摘要（实测 harness 启动报 “row digest … does not match recomputed”，整库拒绝打开）。修复后 44 条事件保留，用例恢复验证 blob 正文搜索。

### ③ capability_policy：memory-migration.json 是合法连接写

**根因。** 09:13 之后新连接会走 `pet/chat/memory_migration.py:423` 的 `import_on_connect`；即使没有旧 `memory.json`，`run_import` 也会在配置目录写导入回执 `memory-migration.json`（`memory_migration.py:406-417`、`_write_json_atomic` :150）。旧用例用“换代前后文件集合完全相等”把这份合法回执也判成泄漏/落盘违约。

**改法（`tests/test_assistant_harness_capability_policy.py`）。** 只放行**那个精确路径**（`memory_migration.receipt_path(config.dir)`），并保留/加强凭据检查：

- 除该回执外新增文件一律失败，原有文件不许消失；
- 换代后 `tmp_path` 下**每个文件**都做两个 Key 的明文字节扫描（回执也不豁免）；
- 原有的日志、声明文本、`assistant.args` 三条检查不变。

### ④ product_e2e_manifest：刷新到当前真实清单

**改法。** `python -B -m tests.product_e2e_manifest --update` 重算基线；当前为 **216 个文件 / 1583 个用例**。同步 `tests/test_product_e2e_manifest.py:19` 的“现行规模”句（216/1583，距下限 40/600 差 176 个文件 / 983 个用例），否则规模守卫红。

本次吸收的真实新增/改名包括：

- 新文件 `test_chat_memory_disconnect.py`（3 个用例）；
- `test_assistant_harness_plan_card.py::test_it_updates_drafts_but_never_overwrites_an_approved_plan`（替换旧名 `test_it_submits_once_and_never_overwrites_an_approved_plan`）；
- `test_assistant_p0_plan_execute.py::test_a_legacy_card_cannot_approve_a_revision_it_has_not_rendered`；
- `test_goal_records_product_regressions.py::test_tool_binding_failure_is_kept_for_next_turn_without_busy_retry`、`::test_a_budget_terminal_asks_the_goal_instead_of_stopping_it_as_unsettled`。

`test_every_manifest_entry_names_a_real_function` 逐条确认基线里的每个名字都能在当前源码扫到，不是手写幻觉。

## 验证

命令均在 `D:/dsh-pet-wt-main` 执行。

| 文件 | 结果 |
| --- | --- |
| `tests/test_agent_write.py` | 95 passed |
| `tests/test_assistant_harness_body_search.py` | 5 passed |
| `tests/test_assistant_harness_capability_policy.py` | 15 passed |
| `tests/test_product_e2e_manifest.py` | 13 passed |
| 四个文件合并跑 | **128 passed**, 2 warnings（既有 `invalid escape sequence '\D'`，与本次改动无关） |
| `python -B -m tests.product_e2e_manifest` | 一致：216 个文件 / 1583 个用例 |
| `python -m ruff check`（上述四个测试 + `tests/product_e2e_manifest.py`） | All checks passed! |
| 附加：`tests/test_c4_compaction_legacy_summary.py`（分类清单里的相邻项，未改） | 3 passed |

## 性能分析

**缺：本批没有性能实测数字。** 改动只是测试夹具与基线刷新，没有产品热路径；报告里的
「95 / 5 / 15 / 13 passed」是行为计数，不是耗时。不拿「可忽略」顶替数字。

## 实机运行记录

- 本机 Windows 真磁盘：`fs_move` 用真实长临时根复现截断（181 字符源），body_search 打开的是
  复制出来的真 Harness store（44 条事件），capability_policy 用真 `Config` 目录与真实回执路径。
- 真 Harness 行为：留存清扫与行摘要校验都由真 store 的启动路径触发，不是 mock。
- **缺**：GUI 操作与截图（本批零产品行为变化），以及全量 pytest（按任务范围只跑聚焦）。

## 整洁度自检

- 未复制产品常量：用例直接 import `AUDIT_ARG_CHARS`，没有在测试里另写一份 120；留存窗口用 harness 自己的 `--test-retention-seconds`，没有在 Python 侧模拟清扫。
- 未自造路径：回执路径复用 `memory_migration.receipt_path`，不手拼 `memory-migration.json`。
- 注释与行为同步：fs_move 的 docstring 改为说明“审计记模型提交原文 + 长值截断”，不再声称两条路径都原样在审计里。
- 有意保留：`tests/product_e2e_baseline.json` 里此前的基线漂移一并被本次刷新吸收（任务要求“按当前真实清单”），没有逐条回滚；`invalid escape sequence '\D'` 的既有告警属别的测试文件，未顺手改。

## 未做 / 需要 reviewer 知道

- 未提交；未改 `pet/` 下任何产品代码。
- 基线相对 HEAD 的 diff 很大（`-1672/+477` 行）。其中既有本次三项新增/改名，也包含工作树此前已存在的基线漂移；刷新后守卫与“真实函数”检查均绿，但提交前仍应逐条 review 整份 `tests/product_e2e_baseline.json` diff。
- 本次未处理分类汇总里的附件重试（真实产品缺陷，另有批次）与 shard4 `0xC0000374`（基础设施）。
- `tests/test_product_e2e_manifest.py` 的 `SyntaxWarning: invalid escape sequence '\D'` 来自其他测试文件，属既有问题，未顺手修改。
