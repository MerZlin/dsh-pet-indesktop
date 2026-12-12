# exec.run 只读搜索命令误拒修复

## 结论

最新真实复测中的 `findstr /N /R ^ attention-out/report.md` 是被 `HG-EXEC-OPAQUE` 误拒：H 的 `exec.run` 以 argv 启动程序，不经 shell；对 `findstr` 而言，`/R` 后单独的 `^` 是 regex pattern 参数，不是 cmd 控制运算符。通用扫描把 argv 中任意 `^` 一概当作 opaque，启发式过严。

`python -c` 拒绝则是预期安全结果：`python` 是解释器，内联代码可执行任意文件/进程操作。`HG-EXEC-INTERPRETER` 应继续触发；没有据此放开 Python、没有移除 opaque 防护、没有修改测评或 `refusals.rs`。

## 改动

`crates/pet-tools/src/lib.rs` 的 `ExecRun::prepare` 只在程序 basename 为 `findstr`、出现 `/R`、其后 pattern 恰好是独立 `^` token 时，不把该 caret token 记录为 opaque。其余 opaque marker 仍按原规则处理。绝对/相对文件路径仍由现有 workspace fence 检查；权限层中的 sensitive roots、credential roots、host switches 和解释器判断均未变。

新增回归测试：

- `findstr /N /R ^ report.md`：pattern 不再产生 opaque 标记。
- `findstr /N ^ report.md`、`findstr /N /R prefix^suffix report.md`、`cmd /c "findstr /R ^ report.md"`：仍产生 opaque 标记。
- 原有 `an_opaque_command_shape_is_reported_to_the_permission_layer`：组合命令仍被标记 opaque。

## 验证记录

均在 `D:/dsh-pet-4.5/worktrees/harness-4.5` 执行：

| 命令 | 退出码 | 结果 |
|---|---:|---|
| `cargo test -p pet-tools findstr_regex_anchor_is_not_a_shell_control_operator -- --exact --nocapture`（修改前） | 101 | 按预期失败：独立 `^` 被错误标记 opaque；证明回归测试捕获原问题。 |
| `cargo test -p pet-tools caret_ -- --nocapture`（初始修正后） | 0 | caret 负向边界通过。 |
| `cargo test -p pet-tools findstr_regex_anchor -- --nocapture` | 0 | 正向回归通过。 |
| `cargo test -p pet-tools caret_outside_a_findstr_regex_pattern_stays_opaque -- --nocapture` | 0 | 非目标 caret 形态仍被拦截。 |
| `cargo test -p pet-tools an_opaque_command_shape_is_reported_to_the_permission_layer -- --nocapture` | 0 | 通用 opaque 保护仍有效。 |
| `cargo test -p pet-permission --test exec_tier a_workspace_tier_answers_the_interpreter_ask_for_an_unattended_turn -- --nocapture` | 0 | 既有解释器 ask 保护测试通过。 |
| `cargo build -p pet-harness` | 0 | H harness 构建成功。 |

重编译的 `target/debug/pet-harness.exe` SHA-256：

`a7b131dc90c705ac05add2f4e5bdf803beab3f755d363eea3bd18a3a2d129292`

## 未验项 / 范围

- 未重跑真实 DeepSeek ATTENTION journey；此处验证的是 argv opaque 判定及 H build，不将终态或测评结果宣称为已修复。
- 未实际执行生产 ATTENTION 文件上的 findstr；工作区允许路径与路径 fence 的通用判断未在此命令级执行测试中复测。
- 未执行 `python -c`；其 `HG-EXEC-INTERPRETER` 拦截逻辑未改动。诊断已记录原调用由 `HG-EXEC-INTERPRETER` 与 `HG-EXEC-OPAQUE` 拒绝；任意解释器的风险成立，继续拒绝。
- 本 H worktree 在进入任务时是无提交的源码快照，`git status` 将整个源码树显示为未跟踪文件，无法通过 `git diff` 将本次改动与它的初始文件状态区分。未提交任何改动。

## 整洁性自检

- 只调整 `ExecRun::prepare` 的 argv marker 识别，并增加同处单测；没有改权限层/runner/测评逻辑。
- 没有新增依赖、配置开关或重复的策略事实；修正了首次运行出现的 unused variable 警告。
- 仍保留并测试了 opaque 构造与命令组合的拒绝边界。

## Astra follow-up：findstr 消费选项解析（追加）

审查发现旧定位逻辑仅查找任意 `/R` token，会把 `/C`、`/G`、`/F` 所消费的下一个参数误认成开关。例如 `findstr /C /R ^ report.md` 中 `/R` 是 `/C` 的 pattern 值；旧逻辑因此把独立 `^` 错误豁免。按审查要求加入 `/C` 反例后，修复前的 `cargo test -p pet-tools caret_outside_a_findstr_regex_pattern_stays_opaque -- --nocapture` 以退出码 101 失败，确认此误放行可复现。

现在对 findstr argv 顺序扫描：识别 `/C`、`/G`、`/F` 的独立形式并跳过其消费参数，也识别 `/C:`、`/G:`、`/F:` 附值形式；只接受未被消费的 `/R` 开关，并仅当它后面的首个非选项参数恰好等于 `^` 时豁免 caret opaque 标记。其它不透明标记照旧处理。

负例覆盖 `findstr /R /C ^`、`/R /G ^`、`/R /F ^`，以及 `/C /R ^`、`/G /R ^`、`/F /R ^`；还覆盖非 `/R` caret、复合 regex caret 和 `cmd /c` 命令字符串。合法正例 `findstr /N /R ^ report.md` 保留。

追加验证（工作目录同上）：

| 命令 | 退出码 | 结果 |
|---|---:|---|
| `cargo test -p pet-tools caret_outside_a_findstr_regex_pattern_stays_opaque -- --nocapture`（增加消费参数负例、修复前） | 101 | `/C /R ^` 被旧逻辑误豁免，测试按预期失败。 |
| `cargo test -p pet-tools caret_ -- --nocapture` | 0 | `/C`、`/G`、`/F` 前后消费形态及其它 caret 负例通过。 |
| `cargo test -p pet-tools findstr_regex_anchor_is_not_a_shell_control_operator -- --exact --nocapture` | 0 | 合法 `findstr /N /R ^ file` 正例通过。 |
| `cargo test -p pet-tools an_opaque_command_shape_is_reported_to_the_permission_layer -- --nocapture` | 0 | 既有命令组合 opaque 负例通过。 |
| `cargo test -p pet-permission --test exec_tier a_workspace_tier_answers_the_interpreter_ask_for_an_unattended_turn -- --nocapture` | 0 | 解释器 ask 权限测试通过。 |
| `cargo build -p pet-harness` | 0 | H harness 重编译成功。 |

最新 `target/debug/pet-harness.exe` SHA-256：

`97a16f154e56670b586a85a3c8b16decc6d6d996a2aa8b6491b3e6d6f47acf7a`

本次仍未重跑真实 ATTENTION journey，也未执行生产文件搜索；本次测试验证的是 findstr 参数 opaque 分类，不代表真实终态复测已通过。`python -c` 未执行，解释器拒绝边界未改。

## 终审补充 · 附值选项

Microsoft Learn 将 `/C:<string>`、`/G:<file>`、`/F:<file>` 分别定义为提供搜索字符串、搜索词文件和目标文件列表的附值选项。`^` 在这些 token 内是选项值的一部分。H 只在明确识别到简单的 `/R` 位置参数搜索、独立 `^` 和至少一个文件参数时豁免该 caret。出现附值选项或其他无法确认的选项时，整组参数继续使用原有 opaque 扫描。[Microsoft Learn](https://learn.microsoft.com/en-us/windows-server/administration/windows-commands/findstr)

`crates/pet-tools/src/findstr.rs` 负责识别可豁免的参数位置，`ExecRun::prepare` 继续负责通用 opaque 扫描。新增负例覆盖 `/R /C:^ file`、`/R /G:^ file`、`/R /F:^ file`，以及三种附了其他值、后面再跟独立 `^` 的形式。旧逻辑在 `/R /C:literal ^ report.md` 上触发断言。合法 `/N /R ^ file` 及既有负例通过。

| 命令 | 退出码 | 结果 |
|---|---:|---|
| `cargo test -p pet-tools --lib tests::caret_outside_a_findstr_regex_pattern_stays_opaque -- --exact`（修复前） | 101 | 复现误豁免 |
| `cargo test -p pet-tools --lib tests::findstr_regex_anchor_is_not_a_shell_control_operator -- --exact` | 0 | 1 项通过 |
| `cargo test -p pet-tools --lib tests::caret_outside_a_findstr_regex_pattern_stays_opaque -- --exact` | 0 | 1 项通过，覆盖附值及既有负例 |
| `cargo test -p pet-tools --lib tests::an_opaque_command_shape_is_reported_to_the_permission_layer -- --exact` | 0 | 1 项通过 |
| `cargo test -p pet-permission --test exec_tier` | 0 | 14 项通过 |
| `cargo test -p pet-tools --test h0_w9_fence` | 0 | 21 项通过 |
| `cargo build -p pet-harness` | 0 | 重编成功 |

本机通过 argv 直接运行 System32 `findstr.exe`，使用本报告作为目标文件。`/N /R ^` 退出 0 并输出带行号的匹配内容。`/R /C:^` 退出 0 并输出匹配内容。`/R /G:^` 与 `/R /F:^` 在该工作目录各退出 2。直接调用验证的是原生程序行为，H 的权限分类以测试结果为准。

最新 `target/debug/pet-harness.exe` SHA-256 为 `58ed21baec432e7864f4ca93a2a0fce653ab6e552a1675755728dd4253db7c5f`。完整证据见同目录 `EXEC-READONLY-FIX-tests.log`。本次未重跑真实 ATTENTION journey，未提交。
