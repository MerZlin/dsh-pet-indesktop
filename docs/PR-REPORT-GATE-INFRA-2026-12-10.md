# GATE-INFRA-FIX

两处测试基础设施问题，不改产品运行时代码。工作树 `D:/dsh-pet-wt-main`（分支
`release/45-final`）与 Harness 工作树 `D:/dsh-pet-4.5/worktrees/harness-4.5` 均未提交。

结论先说：

- 码表守卫不再跳过：真源改成**二进制自己的导出**（新增 `pet-harness reason-codes`），
  读源码那条路整个删掉了。
- 没有二进制、二进制太旧、显式注册表指错 —— 三种都判红。
- 分片脚本预检就跑这份导出，并把解析到的绝对路径钉进子进程。

> **归档（2026-12-11）**：本报告由仓库根 `GATE-INFRA-FIX.md` 移入 `docs/`（正文无日期，
> 文件名日期取文件 mtime 2026-12-10）；索引登记见 `docs/INDEX.md`「PR 报告存档」。
> 实机运行记录见 §7；**缺**：真实 CI（hosted runner）跑过，本机只到 Git Bash + 真二进制。

## 1. 修改文件说明

| 文件 | 本批变更 | 说明 |
| --- | --- | --- |
| `crates/pet-harness/src/main.rs`（H） | 新增命令 + 2 条聚焦测试 | `reason-codes` 导出，见 §3 |
| `tests/test_harness_projection.py` | 替换旧实现，新增约 120 行 | 守卫改为查询二进制；无二进制时读快照且与实时导出互校；11 条用例/参数 |
| `scripts/ci_shards.py` | +28 / −6 | 预检跑 `reason-codes`，把绝对路径钉进 `PET_HARNESS_BIN` |
| `tests/test_ci_shards_env.py` | +21 | 钉住"预检解析到哪一份，子进程就查哪一份" |
| `scripts/ci_harness_registry.py` | 新增 | CI 注册表供给：源码 → 二进制 → committed 快照，三端同一条 |
| `tests/test_ci_harness_registry.py` | 新增（15 条） | 源码解析、形状判红、环境文件、快照兜底、活源与快照漂移、快照 provenance |
| `.github/workflows/pr-test.yml` | +30 | 可选源码检出 + 可选构建 + 注册表步骤（三端同一段，默认走快照） |
| `tests/fixtures/harness_reason_codes.json` | 新增（1664 B） | 机器生成快照：30 个码 + provenance（命令/时间/源码/引擎 SHA） |
| `tests/test_ci_workflows.py` | 约 +25（numstat 35/5，含本分支既有改动） | 钉住"这一步三端都跑、且在 pytest 之前" |
| `tests/test_harness_lane_send_text_callers.py` | +2 / −1 | 合成路径引用加 `citation-exempt`（上一批已做） |
| `docs/PR-REPORT-GATE-INFRA-2026-12-10.md` | 重写 | 本报告 |

关于数字的诚实说明：

- `tests/test_harness_projection.py` 在工作树里**本来就带未提交改动**（`import os` /
  `Path`、常量引用解析循环）。`git diff --numstat` 报的 106 / 29 是「既有改动 + 本批」
  之和；上表只算本批。
- `scripts/ci_shards.py` 同样带着本分支更早的未提交工作（分片/隔离族整套）。numstat
  报 187 / 16，其中本批是 +28 / −6（探针循环 15 行、`_identity_path` 11 行、主流程钉
  路径 5 行、docstring 与 import 各 1–3 行）。
- Harness 工作树 `git log` 为空（分支没有任何提交），拿不到 `diff --numstat`，也拿不到
  commit SHA；下文给的 SHA 是**产物**的 SHA-256。
- `tests/test_harness_lane_send_text_callers.py` 仍未纳入版本控制（`??`）。

## 2. 为什么不让产品测试读源码、也不再跳过

旧守卫有两条出口，这次都堵掉了：

1. **产品测试自己读 `crates/pet-kernel/src/event.rs`**：要求跑测试的机器上有 Rust
   源码树。打包安装、只装二进制的 CI 没有这棵树；把「这台机器有没有源码」当成
   「产品码表有没有漏项」，判定语义本身就是错的。（读源码本身没被否定——它现在
   只出现在 CI 供给脚本里，作为一个显式输入，见 §6。）
2. **没源码就 `pytest.skip`**：跳过在 CI 上是永久的——守卫永远绿，覆盖为零。上一版
   把「有二进制没源码」也归进跳过，等于把这条路走到黑。

替代方案与取舍：

- **手抄一份码表**：直接违反"单一真源"，而且漂移方向正好是最贵的两种（产品认识
  Harness 不写的码 / Harness 写了产品不认识的码，界面上一律表现成「状态未知」）。
- **回落本机兄弟目录**（`dsh-pet-4.5/worktrees/harness-4.5`）：产品测试不依赖另一个
  仓库的路径存在，这条原则写在 `tests/test_harness_projection.py` 的模块文档里。
- **问二进制**：唯一同时满足「打包机可用」「CI 可复现」「不是第二份真源」的形态。
  代价是 Harness 要开一个只读命令，所以本批在 H 侧加了最小实现。
- **committed 快照**：不是手抄表，而是 `pet-harness reason-codes` 的机器产物（命令、
  生成时间、源码文件、引擎 SHA 都在 provenance 里）。它只在**没有活源**时被读；
  有源码或二进制时必须与它一致，不一致判红并要求刷新。它的作用是在没有 Harness 的
  三端 runner 上保留同一条判据，而不是替代真源。

## 3. H 侧：`pet-harness reason-codes`

### 3.1 形状

```
$ pet-harness reason-codes
{
  "schema": "pet-harness.reason-codes/1",
  "terminals": {
    "budget": [...8 个码...],
    "cancelled": [...6 个码...],
    "completed": ["completed_verified"],
    "delivered_unverified": ["delivered_without_criteria"],
    "failed": [...15 个码...]
  }
}
```

- 每个终态一组，组名就是终态名；`side_effect_unknown_unresolved` 同时出现在
  `failed` 与 `cancelled`（码表本来就这么定义，去重由读者做）。
- 五组**直接引用 kernel 常量**（`REASON_CODES_*`），不是把字符串再写一遍：
  `stream_idle_timeout` / `budget_parent_exhausted` 这类以常量形式注册的码因此自动跟着走
  ——它们正是历史上漏过的那一类。
- 不打开 store、不连模型、不读环境变量：只打印编译期常量，退出码 0。

### 3.2 聚焦测试（`crates/pet-harness/src/main.rs`）

- `the_reason_code_export_is_the_kernel_registry_itself`：导出的五个数组必须与
  `pet_kernel::event::REASON_CODES_*` 逐项相等。这条挡的是"以后有人把导出改成手写
  名单"——手写的那份会漂，而引用常量的这份不会。
- `the_reason_code_export_reads_as_machine_input`：五个终态都在、每组非空、每个码是
  小写蛇形、并集含 `stream_idle_timeout`（常量引用确实展开过）、命令返回 0、`help`
  里能看到这个命令。

实测：

```
$ cargo test -p pet-harness --bin pet-harness reason_code
running 2 tests
test tests::the_reason_code_export_is_the_kernel_registry_itself ... ok
test tests::the_reason_code_export_reads_as_machine_input ... ok
2 passed; 0 failed; 37 filtered out; finished in 0.00s
```

### 3.3 产物与门禁

| 项 | 值 |
| --- | --- |
| 构建 | `cargo build --release -p pet-harness`，37.22s，无告警 |
| 产物 | `D:/dsh-pet-4.5/worktrees/harness-4.5/target/release/pet-harness.exe` |
| **新 release SHA-256** | `0bd36d87e5a20db14a43e2367775304a15bd2611c3bfec2330c758b268e251fd` |
| `reason-codes` 输出 SHA-256 | `56c066c5ebd351faf815187ed3ea741321ecf09025837792bcfefedb224d6f91` |
| `cargo run -p xtask -- check` | `PASS: no drift found`（11 contracts、88 fixture、15 generated files） |

## 4. 产品侧守卫

`_registered_reason_codes()` 三条路径，顺序固定：

1. `PET_HARNESS_REASON_REGISTRY`（绝对路径、文件存在）→ 读该 JSON 快照。**指错判红**。
   快照的唯一合法来源就是同一条命令（`pet-harness reason-codes > x.json`），用它是为了让
   分片/CI 把「本次核对的注册表」作为可复现参数传进来，而不是让测试去猜二进制。
2. 否则问二进制：`subprocess.run([binary, "reason-codes"])`，退出码非 0 判红并给出
   重建提示，stdout 按 schema 解析。
3. 找不到二进制 → 判红，消息说明设 `PET_HARNESS_BIN`。**不再有 skip 分支。**

解析不是宽松的：schema 不是 `pet-harness.reason-codes/1`、缺 `terminals`、某组是空表、
组里有非字符串 —— 每条都判红。这些都是"看起来像数据、实际证明不了任何东西"的形状，
放过它们会让「一个都不许漏」恒真。

用例（`tests/test_harness_projection.py`）：

- `test_every_registered_harness_reason_code_has_a_product_mapping`（守卫本体）；
- `test_a_missing_binary_is_red_not_skipped`（`lookup=lambda: None` → 红）；
- `test_an_explicit_registry_that_does_not_exist_is_red`（显式注册表负例，保留）；
- `test_the_snapshot_override_reads_the_same_registry_as_the_binary`（快照与二进制读出同一组码）；
- `test_a_malformed_export_is_red`（5 个参数：非 JSON、schema 不符、缺 `terminals`、
  空组、非字符串码）。

## 5. `scripts/ci_shards.py`

- **预检**：`_IDENTITY_PROBE` 在记录身份时依次跑 `version` 与 `reason-codes`。后者非 0
  就当场失败并说明"这个构建没有 reason-code 导出，重建 pet-harness"——不再等到四个分片
  各红一次才发现；成功时把导出内容的 SHA-256 打进食指行（可对照 §3.3 的
  `56c066…`）。
- **可复现传参**：预检解析到的绝对路径写进 `child_env["PET_HARNESS_BIN"]`，收集、
  分片、隔离族、用例子进程读的都是同一份文件，而不是各自再调一次定位器（同槽按
  mtime 取最新，正好可能在两次 spawn 之间换人）。跨片 SHA 比对保持原样。
- **聚焦用例**：`tests/test_ci_shards_env.py::test_the_resolved_engine_path_is_pinned_into_every_child`
  断言收集、四个分片与隔离族拿到的都是预检那一份，且预检日志里点名了它。
- 模块文档同步写明这两点。

模拟验证（把 `PET_HARNESS_DEV_TARGETS` 指向两个不存在的目录，确认子进程仍解析到钉住
的那份）：

```
identity: PET_HARNESS_BIN=<unset> path=D:\...\target\release\pet-harness.exe
          sha256=0bd36d87… mtime=2026-12-09T22:58:28Z
          (…: version exit=0 / …: reason-codes exit=0 sha256=56c066c5…)
pinned: D:\...\target\release\pet-harness.exe
child exit: 0   1 passed
```

## 6. CI 供应：三端同一条路径

`pr-test.yml` 里加了三个步骤，排在所有 pytest 之前（`tests/test_ci_workflows.py`
钉住"三端都跑、且在主套件与 Windows 分片之前"）：

1. `Checkout harness source (optional)`：仓库变量 `HARNESS_REPO` / `HARNESS_REF` 存在时
   把 Harness 仓库检出到 `.harness-src`。**只看仓库变量，不看 `runner.os`。**
2. `Build harness engine (optional)`：同一条件下 `cargo build --release -p pet-harness`，
   把绝对路径写进 `PET_HARNESS_BIN`——Windows 分片的身份预检要的就是真二进制。
3. `Harness reason-code registry`：**无 `if:`**，三端每条腿都跑
   `python scripts/ci_harness_registry.py --env-file "$GITHUB_ENV"`。

脚本的解析顺序（与 §3 的导出同一份数据）：

| 顺序 | 输入 | 产出 |
| --- | --- | --- |
| 1 | `--src` / `PET_HARNESS_SRC` / `$GITHUB_WORKSPACE/.harness-src` / 本机工作树 / 二进制旁的构建树，含 `crates/pet-kernel/src/event.rs` | 解析 `REASON_CODES_*` → 同一 schema 的 JSON |
| 2 | `--bin` / `PET_HARNESS_BIN` / 产品定位器 | 跑 `pet-harness reason-codes` → 同一 schema 的 JSON |
| 3 | 提交进仓库的机器生成快照 `tests/fixtures/harness_reason_codes.json` | 直接读它；**不跳过、不空表** |
| 4 | 连快照都不在 | 退出码 2（仓库损坏，不是"这台机器没有引擎"） |

**活源优先且必须与快照一致**：只要解析到源码或二进制，就实时导出，再与快照逐码比对；
不一致退出 1，提示 `--snapshot` 刷新并提交。快照因此不会是无人维护的第二真源——
引擎在的地方就一定拿引擎纠正它。

产物落 `$RUNNER_TEMP/pet-harness-reason-codes.json`，经 `PET_HARNESS_REASON_REGISTRY`
交给产品测试；走二进制时同时把 `PET_HARNESS_BIN` 交给分片脚本，两条门读同一份引擎。
三条来源在本机产出的码表字节完全一致（同为 `56c066c5…`）。

### 6.1 快照

| 项 | 值 |
| --- | --- |
| 文件 | `tests/fixtures/harness_reason_codes.json`（1664 B，30 个码） |
| 生成命令 | `python scripts/ci_harness_registry.py --snapshot tests/fixtures/harness_reason_codes.json` |
| 码表 SHA-256 | `56c066c5ebd351faf815187ed3ea741321ecf09025837792bcfefedb224d6f91` |
| provenance | `command`（`pet-harness reason-codes`）、`generatedAt`、`generator`、`origin`、`source=crates/pet-kernel/src/event.rs`、`engine={name,version,target,sha256=0bd36d…}` |
| 不含 | 密钥、令牌、本机绝对路径（provenance 只有相对源码路径与产物哈希） |

产品测试里也有同样一条规则：有二进制 → 实时导出并与快照比对，漂移判红；没有二进制 →
读快照。两条路径都不 skip。

### 6.2 三端各自怎么拿到注册表

| 平台 | 默认（仓库变量未设） | 设了 `HARNESS_REPO` 之后 |
| --- | --- | --- |
| Windows (`windows-latest`) | 读提交的快照 → **通过**（分片步骤另论，见 §9） | 检出 + 构建 → 实时导出并与快照比对，漂移红 |
| Linux (`ubuntu-latest`) | 读提交的快照 → **通过** | 同上（linux 目标） |
| macOS (`macos-latest`) | 读提交的快照 → **通过** | 同上（arm64 目标） |

所以注册表这一步现在默认不需要任何仓库变量；`HARNESS_REPO` 只用来加一层实时校验
（源码/引擎与快照是否一致）。

## 7. 实机运行记录（验证命令与真实输出）

环境：Windows 10，Python 3.13，PySide6 6.11.2。

| 命令 | 结果 |
| --- | --- |
| `pytest tests/test_harness_projection.py -q` | **65 passed**（4.34s） |
| `pytest tests/test_harness_lane_send_text_callers.py -q` | **5 passed**（48.50s，含整棵 `pet/` AST 扫描） |
| `pytest tests/test_harness_lane_send_text_callers.py tests/test_ci_workflows.py -q` | **82 passed** |
| `pytest tests/test_ci_shards_env.py -q` | **7 passed** |
| `pytest tests/test_ci_harness_registry.py -q` | **15 passed**（4.58s） |
| `pytest tests/test_ci_workflows.py -q` | **80 passed**（5.04s） |
| 四文件合并（ci_workflows / ci_shards_env / projection / registry） | **167 passed**（17.73s） |
| `bash -n`（新增两个 `run:` 块，Git Bash） | 两段均 `exit=0` |
| `python scripts/ci_harness_registry.py --snapshot tests/fixtures/…` | 生成 1664 B 快照，30 个码，`sha256=56c066c5…` |
| `PET_HARNESS_BIN=<不存在> pytest …::test_every_registered…` | **1 passed**（无二进制 → 读快照，不 skip） |
| `python scripts/ci_harness_registry.py --env-file …` | `source:…event.rs`，30 个码，`sha256=56c066c5…` |
| 同脚本 `--check` | 同一份 exit 0；多一个码 exit 1（漂移判红） |
| `pytest tests/test_reference_citations.py -q` | **20 passed**（77.78s） |
| `ruff check pet/ tests/`（CI 同口径） | `All checks passed!` |
| `ruff check` 两份测试 + `scripts/ci_shards.py` | `All checks passed!` |
| `python scripts/check_citations.py --check` | 616 条：通过 518、**判红 0**、不可验证 34、豁免 64，exit 0 |
| `python scripts/check_citations.py --check tests/test_harness_projection.py scripts/ci_shards.py` | 0 条引用，判红 0 |
| `cargo test -p pet-harness --bin pet-harness reason_code` | **2 passed** |
| `cargo run -p xtask -- check` | `PASS: no drift found` |

旧二进制（`target/debug`，06:19 构建，无该命令）：

```
$ PET_HARNESS_BIN=…\target\debug\pet-harness.exe pytest …::test_every_registered… -q
E  AssertionError: … pet-harness.exe reason-codes 退出码 2：
   'pet-harness: unknown command "reason-codes"; try `pet-harness help`'；
   旧构建没有这个导出，重建 pet-harness
1 failed
```

—— 判红且消息可操作，符合"不能跳过、不能伪造"的要求。

## 8. 性能分析

- `reason-codes` 实测 10 次：最小 19.6 ms、中位 **24.3 ms**、最大 805 ms（首次冷缓存）。
  纯进程启动 + 一次 JSON 序列化；不打开 store、不连网络、不起线程。
- 守卫用例调用 0.03 s（一次子进程），快照用例 0.07 s（两次子进程）；
  0.78 s 的 setup 是 pytest 导入与 fixture 预热，与本批无关。
- `ci_shards` 预检多一次子进程（约 25 ms），换来的是"旧构建在预检就失败"，而不是四个
  分片各红一轮。
- 产品运行时不读这份导出：`pet/` 没有新增 import、没有新增进程/线程/磁盘访问。

## 9. 边界、未做与需要决定的事

- **未提交**：产品侧与 Harness 侧都留在工作树里。H 没有 git 历史，所以只有产物 SHA，
  没有 commit SHA。
- **CI 供应**：`pr-test.yml` 三端同一条路径（§6）。默认（无 `HARNESS_REPO`、无二进制）
  读提交的 `tests/fixtures/harness_reason_codes.json`，注册表这一步在三端都通过；
  `HARNESS_REPO` 只用于额外的实时校验（有源码/引擎时与快照比对，漂移红）。
- **Windows 分片门仍要求引擎（既有门，本批未改）**：`scripts/ci_shards.py` 的身份预检
  需要真实二进制，托管 Windows runner 默认没有，所以那条步骤仍会红。它守的是"整套件
  在无引擎时不许静默跑完"，与注册表门是两件事；要不要放宽（或让 CI 预置引擎）需要单独
  决定，我没有为了绿去改它。
- **快照未入库**：`tests/fixtures/harness_reason_codes.json` 目前是未跟踪文件，提交时
  要和代码一起 `git add`；否则三端会退回到"没有兜底"并判红。
- **未真实运行**：托管 CI 本身（无网络、无 runner）；`Checkout harness source` / `Build
  harness engine` 两个 `if: vars.HARNESS_REPO != ''` 的步骤没有被执行过（变量未设），
  只做了结构断言与 `bash -n` 语法检查；三端交叉验证（Linux/macOS 上的 `cargo build`、
  分片预检）未跑。
- **已安装的旧二进制**：任何还在跑旧构建的机器上，这条用例会红（设计如此）。发布时
  需要把 Harness 一起升级。
- **未跑全量 pytest / 未跑完整 `ci_shards`**：改动集中在测试文件、CI 脚本与 Harness 的
  一个只读命令；已跑 `test_ci_workflows` / `test_ci_shards_env` / `test_harness_projection` /
  `test_ci_harness_registry`（167 passed）、引用门用例、全仓 `ruff`、Harness 聚焦测试与
  `xtask check`，并用模拟子进程验证了钉住的环境变量生效。
- `tests/test_harness_lane_send_text_callers.py` 仍未纳入版本控制，提交时要一起 `git add`。
