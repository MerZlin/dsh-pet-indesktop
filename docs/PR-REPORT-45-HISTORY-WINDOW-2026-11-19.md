# Harness 会话首屏：有界历史读取

基线 `f999d77a`（`main`，含既有本地变更）。

## 契约与实现

选产品侧分支，不改契约。Harness 的 `contracts/ipc-v1.md:239–259` 定义高水位和 `continueFromSequence`；后者只从旧往新继续，不能直接返回末尾。既有 `crates/pet-types/src/contracts/ipc.rs:287–293,369–388` 已声明 `live_only` 与 `fromSequence`/`limitEvents`。`crates/pet-rpc/src/server.rs:2614–2663,3077–3118` 原子读取已发布 H 并订阅、支持给定起点的有界升序读。声明里的可选 `toSequence` 在当前服务端未执行，因此产品通过 `limitEvents` 控制数量，再按请求范围筛掉保留期前移可能带来的越界事件。`crates/pet-harness/src/acp.rs:359–395,828–857` 是另一条 ACP `session/load` 路径，前向有界重放，不是桌宠首屏入口。

首屏订阅使用 `live_only`，随后最多读取最后 200 个事件，只恢复末轮正文；每次明确点击「载入更早的消息」再向前取最多 64 条。失败保持已显示内容，按钮可重试。历史翻页不会改动实时投影，也不新增弹窗、定时轮询或配置项。

## 修改文件说明

- `pet/harness_client/client.py`：有界 attach 与纯读范围接口；原 `attach` 的恢复语义不变。
- `pet/harness_client/projection.py`：接受明确的历史后缀，并合并此前已到达的当前轮实时状态。
- `pet/assistant/harness_session.py`：历史打开显式选用有界 attach；其他 `attach_turn` 调用不变。
- `pet/assistant/harness_sessions.py`：首屏、前一页游标、跨页同轮拼接与正文读回。
- `pet/assistant/harness_history_ui.py`：新增 180 行；页内入口、后台读取、失败重试及滚动锚点。
- `pet/assistant/harness_lane.py`：换会话后切换历史页，复用内存中的侧栏索引，避免选择时重复 `session.list`。
- `pet/assistant/panel.py`：只加清理、空态、插入而不贴底的钩子；8130 → 8135 行 / 8196。
- `tests/test_assistant_harness_history_window.py`：新增 125 行，真实窗口、子进程及竞态守卫。
- `AGENTS.md`：更新职责和面板行数；本报告及 `docs/INDEX.md` 登记证据。现有工作树有未跟踪实现文件及预先存在的改动，不能用相对 HEAD 的总 diff 推断本批增删。

## 性能分析

Windows 11 26300 / Python 3.13.7 / PySide6 6.11.2 / SQLite 3.50.4；真 `pet-harness.exe`（既有 debug 构建），三档各 7 次计时 + 1 次计数。每档使用原有 `scripts/bench_session_open.py`，没有更改脚本或脚本断言。首屏定义为选择会话到可交互，不含服务启动。

| 事件 | 首屏 p50 / p95 旧→新（ms） | RPC 旧→新 | 实际入站旧→新（字节） |
|---:|---:|---:|---:|
| 2,000 | 1,659.76 / 1,688.80 → 133.40 / 154.41 | 3 → 3 | 6,446,580 → 314,414 |
| 10,000 | 5,785.73 / 5,861.62 → 180.66 / 195.51 | 43 → 3 | 19,056,586 → 315,973 |
| 50,000 | 26,964.46 / 28,498.22 → 395.79 / 409.13 | 245 → 3 | 82,021,817 → 316,371 |

三档打开均为 `session.attach`、`event.fetch`、`blob.read` 各一次。50,000 档包含启动则 p50/p95 为 9,508.06 / 9,910.59 ms；服务启动、`blob.read` 引用核验的 SQLite 扫描不是本次的事件历史传输，未修改 Rust。L1 全量重建仍是基准的独立对照：p50/p95 分别为 16.80/18.38、80.98/89.03、401.69/415.91 ms，不是首屏执行路径。没有新增常驻开销；每次点击翻页新增一条短寿命线程、一次事件页 RPC 和该页实际需要的 blob 请求，事件与控件随用户明确载入的历史增长，切换清除；未测前翻页面的分位或 RSS。

## 实机运行记录

| 命令（产品工作树） | 退出码 / 结果 |
|---|---|
| `python scripts/bench_session_open.py` | 0；三档 ×（7 次计时 + 1 次计数） |
| `python -m pytest tests/test_assistant_harness_history_window.py tests/test_assistant_harness_sessions.py tests/test_assistant_harness_import.py tests/test_assistant_harness_reconcile_e2e.py -q` | 0；22 passed |
| `python -m pytest tests/test_harness_projection.py tests/test_harness_client_protocol.py -q` | 0；95 passed |
| `python -m pytest tests/test_architecture.py -q` | 0；22 passed |
| `python -m ruff check pet/ tests/` | 0；无告警 |
| `python -m pytest tests/test_assistant_harness_history_window.py -q`（消融后复跑） | 0；2 passed |
| `python -m pytest tests/test_pr_report_discipline.py -q -k 'HISTORY-WINDOW or template or norm'` | 0；6 passed，479 deselected |
| `git diff --check -- AGENTS.md docs/INDEX.md pet/assistant/panel.py` | 0；仅 Git 换行格式提示 |
| 从 Harness 工作树运行 `python D:/dsh-pet-wt-main/scripts/bench_session_open.py --sizes 0` | 2；argparse 明确拒绝非法规模 |

真实 stdio 测试用 offscreen Qt 点按钮：模拟一次读取故障后现有气泡仍在；真请求重试成功，事件数增长并保持视口锚点；前翻后序号正好为 1..512，最老一批的用户与助手正文逐字相等。独立进程把 `RECENT_HISTORY_EVENTS` 注入为 512（对夹具即取消限制），用例在 `tests/test_assistant_harness_history_window.py:60` 红，`assert 512 < 512`；退出 1、1 failed、1 deselected，未改磁盘代码。旧实现红灯为实际 `resume` 而非 `live_only`。**未更改任何既有断言、没有新增 skip/xfail。** 不跑全量 pytest，没有契约变更，未跑 Cargo。未做屏幕合成、其他 DPI、超长单轮的性能实测。
