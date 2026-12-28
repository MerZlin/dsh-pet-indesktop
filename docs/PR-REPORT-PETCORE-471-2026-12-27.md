# PetCore 5.0 与主分支集成检查（2026-12-27）

[PR #471](https://github.com/MerZlin/dsh-pet-indesktop/pull/471) · [L247](PETCORE-LOG.md#l247-50-集成检查2026-12-27) · [报告索引](INDEX.md#pr-报告存档)

## 一、核心特性

Windows Python 3.11 上更新 DSH 桥接插件时，旧目录联接会被识别并改指新插件，旧目标文件保留。恢复 PR 的合并提交检查，保留所有平台和测试族。4.5 未纳入本次验证。

## 二、修改文件说明

集成提交 `4c4b103f` 接入 `main@34d810b1`。以下五项按 `git diff --numstat d238b477 4c4b103f` 计入主分支同步量，其他上游文件沿用主分支。

| 冲突文件 | 增删 | 处理理由 |
| --- | --- | --- |
| `.gitignore` | +2/−0 | 同时忽略临时素材与发布包。 |
| `docs/INDEX.md` | +20/−2 | 保留两支报告入口。 |
| `docs/SETTINGS-CHANGE-GATES.md` | +35/−0 | 合并两边既有设置记录。 |
| `pet/app.py` | +420/−116 | 排除自行释放的聊天窗和关闭即删除的窗口，其他对话框直接调用 deleteLater，避免回调访问失效对象。 |
| `tests/test_desktop_pet_features.py` | +11/−8 | 沿用目录化的 Agent 模块路径与协议文档例外，保留历史引文的精确检查。 |

以下按 `git diff --numstat 4c4b103f` 统计，新增本报告，无删除文件。

| 文件 | 增删 | 用途 |
| --- | --- | --- |
| `petcore/platform/dsh_install.py` | +7/−1 | 补齐旧版 Python 对目录联接的识别。 |
| `tests/test_petcore_dsh.py` | +3/−1 | 跨版本检查旧链接消失且两个旧目标保留。 |
| `pet/festival/calendar.py` | +2/−3 | 去掉已过期的节假日表截止日说明。 |
| `pet/island/balance.py` | +1/−2 | 对齐计费降级说明，计费代码不变。 |
| `tests/test_balance.py` | +9/−9 | 保留周五、周六及切换扫描断言，选择早于数据表的日期。 |
| `tests/test_runtime_dependencies.py` | +16/−1 | 将 Essentials 所供的 PySide6 模块对应到已声明的元包，测试未声明和异名反例。 |
| `.github/workflows/pr-test.yml` | +2/−2 | Linux 安装 libpulse0 供 QtMultimedia 加载，同步分片说明。 |
| `scripts/ci_shards.py` | +17/−10 | Windows 将静默模式单独运行，其他主套件按文件分八组，任一失败仍退出非零。 |
| `tests/test_ci_workflows.py` | +10/−0 | 验证分片前后文件多重集相同且无空片。 |
| `docs/INDEX.md` | +1/−0 | 登记报告。 |
| `docs/PETCORE-LOG-INDEX.md` | +1/−0 | 登记 L247。 |
| `docs/PETCORE-LOG.md` | +6/−0 | 记录兼容性边界。 |
| `pet/chat/memory.py` | +1/−1 | 读取和写入话题使用同一时钟，避免读回时错误归档。 |
| `tests/test_memory_recall.py` | +11/−0 | 测试期限前一秒与到期时的归档判定，给分组读取提供时钟值。 |
| `tests/test_petcore_music_title.py` | +3/−3 | 保留等价断言，改用主分支目录化后的标题模块。 |
| 本报告 | +73/−0 | 汇总集成决策、实测和限制。 |

## 三、实现要点

3.11 缺少 Path.is_junction，符号链接检查未命中时在 Windows 查询 lstat 的 IO_REPARSE_TAG_MOUNT_POINT。保留已有的非递归摘链和真实目录保护。3.12 及以上继续使用原生接口。

## 四、性能分析

Windows 11 build 26300、CPython 3.11.17，`python .scratch/perf.py` 在临时目录创建真实目录及 mklink /J 联接。对每类路径执行 `timeit.repeat(f, number=1000, repeat=7)`，取每次调用中位数。旧版 3.11 的有效检查为 Path.is_symlink。联接由 87.469 变为 167.760 微秒，普通目录 81.499 到 180.501 微秒，缺失路径 60.433 到 114.995 微秒。新判断只在显式安装或迁移插件时多一次本地元数据查询，常驻轮询每秒增加 0 次。没有新增网络、后台线程或常驻缓存。CI 对 675 个文件分组耗时 17.103 微秒，同样取 7 组各千次的中位数。Windows 主套件顺序进程从 4 增至 9，最多同时一个，临时列表随文件数线性增长。

同机 `python .scratch/clock_perf.py` 对 10 条话题的临时 memory.json 各运行 7 组，每组 100 次 load。基线 4c4b103f 为 773.926 微秒，当前为 875.291 微秒（组中位数，测试分片并行期间测得，含磁盘读，不能单独归因于函数调用）。每次读取仍取一次时间，默认时钟实现相同，无新增 I/O、持久状态或线程。

## 五、实机运行记录

真实 NTFS 临时目录下的探针输出为 `link old False`、`link new True`、`real new False`、`missing new False`。安装测试验证更新后 bridge 解析到 local-plugins，旧 index.js 和旧通道目录仍存在。没有改动实际用户的 DSH 配置。

## 六、测试与验证

- [初始分支检查](https://github.com/MerZlin/dsh-pet-indesktop/actions/runs/52051883018) 记录三端失败。Windows 3.11.17、PySide6 6.12.1、lunar-python 1.5.0 执行 `python -m pytest -q tests/test_balance.py tests/test_petcore_dsh.py -k "repoints_stale or statutory_holiday_name or pricing_degrades"`，修复前 `3 failed, 44 deselected`。
- 修复后 `python -m pytest -q tests/test_balance.py tests/test_petcore_dsh.py tests/test_runtime_dependencies.py tests/test_ci_workflows.py tests/test_quiet_mode.py tests/test_petcore_reminder_ports.py tests/test_petcore_p4_fixes.py --tb=short` 得到 `197 passed in 26.13s`。Node 24.21.0 执行工作流的八个桥接测试文件，44 通过。运行 `node integrations/dsh-pet-bridge/verify_import.mjs` 返回 `source bans OK`。

- 接入主分支后两条话题恢复断言失败，新增归档边界用例也在期限前一秒误判，标题等价测试报 ImportError。修复后 `python -m pytest -q tests/test_memory_recall.py tests/test_petcore_music_title.py tests/test_chat_memory.py --tb=short` 得到 `139 passed in 14.59s`。

- 压力验证执行 `python .scratch/load.py`，启动 16 个低优先级计算进程，三轮开始时 CPU 均为 100%。每轮运行 `python -m pytest -q --tb=short -p no:cacheprovider tests/test_quiet_mode.py tests/test_memory_recall.py tests/test_petcore_dsh.py tests/test_petcore_reminder_ports.py tests/test_chat_window_lifecycle.py`，各 168 通过，耗时 35.22、28.44、25.83 秒。负载进程已回收。

- 最终全仓 `python .scratch/final.py` 在 Windows 3.11 离屏、空密钥环、NO_PROXY 为空格的环境中先执行 `python -m pytest -q -p no:cacheprovider --collect-only`，按 scripts/ci_shards.py 的 partition 分配主套件，另分 WebM 和低优先级预热两组。675 个文件各执行一次，11 个独立进程并行执行 `python -m pytest -q -p no:cacheprovider --tb=short --junitxml=…`，退出码均为 0。收集与 JUnit 均为 13,090 项，13,065 通过，25 跳过。最长分组 582.10 秒。`ruff check .` 返回 `All checks passed!`。

## 七、已知限制与后续

Windows 原生异常的栈顶在静默模式用例清理阶段。进程隔离缩短跨测试族共享 Qt 状态的时间，尚未证明内存错误的根因。Ubuntu 和 macOS 的结果以 PR 实际运行记录为准。

## 八、风险与回滚

保留分支历史和旧插件目录。回滚安装器兼容改动会使 Python 3.11 再次无法识别旧联接。CI 分片和音频环境可独立回滚，均不写用户配置。

## 九、第二轮改进

[首轮正式检查](https://github.com/MerZlin/dsh-pet-indesktop/actions/runs/52057027934) 的 Windows 3.11、Ubuntu 和 macOS 通过。Windows 3.13 分片 3 在 `test_memory_trim.py:966` 处理全局事件时访问冲突。以 `e0b260dc` 为基线，本轮只调整测试、工作流和记录。

| 文件 | 增删 | 目的 |
| --- | --- | --- |
| `tests/test_memory_trim.py` | +17/−5 | 保留 GUI 引用，等到真实 worker 的回调桥销毁，核对销毁线程与单次气泡。只对本例对象投递延迟删除。 |
| `scripts/ci_shards.py` | +4/−5 | 内存回收与静默模式各运行在独立进程中，任意一组失败均阻止通过。 |
| `tests/test_ci_workflows.py` | +3/−1 | 验证两组隔离和完整覆盖，旧分片函数下新增断言失败。 |
| `.github/workflows/pr-test.yml` | +1/−1 | 同步分片说明。 |
| `docs/PETCORE-LOG.md` | +5/−0 | 添加 L248，记录故障范围。 |
| `docs/PETCORE-LOG-INDEX.md` | +1/−0 | 增加检索入口。 |
| 本报告 | +19/−0 | 追加实测、风险和后续验证，无文件增删。 |

- 实机 Windows 11、Python 3.13.17、PySide6 6.12.1 执行 `python -m pytest -q @.scratch/shard3.txt --tb=short`。使用原分片 83 个文件，1,564 通过、3 跳过，159.92 秒，本机未复现原生异常。无法据此认定访问冲突根因。
- 更改后 `python -m pytest -q tests/test_memory_trim.py tests/test_ci_workflows.py --tb=short` 在 3.11 和 3.13 各通过 121 项。3.13 执行 `python .scratch/load313.py`，16 个计算进程、每轮开始时 CPU 100%，组合 memory_trim、quiet_mode、memory_recall、chat_window_lifecycle 和 ci_workflows，三轮各 253 通过，17.28、15.75、18.36 秒。
- 同机执行 `python .scratch/perf.py`，675 文件分为 10 组，7 组各 1,000 次，单次中位数 44.998 微秒。Windows 每次门禁新增一个顺序 pytest 进程。应用新增常驻对象、线程、磁盘和网络请求均为 0。
- `python .scratch/final313.py` 沿用第一轮全仓方法，12 组全部退出 0，最长 413.87 秒。675 个文件收集及执行 13,090 项，13,065 通过，25 跳过。独立内存回收组 57 通过，用时 2.16 秒。

## 十、第三轮改进

[第二轮正式检查的 Windows 3.13 日志](https://github.com/MerZlin/dsh-pet-indesktop/actions/runs/52060753791/job/160972977706) 中内存回收和静默模式均通过，分片 7 在 `test_quick_chat.py:59` 清理窗口时访问冲突。另一线程仍在写会话。以下为相对 `eb10b1d2` 的改动，仅涉及测试、工作流和记录。

| 文件 | 增删 | 目的 |
| --- | --- | --- |
| `tests/test_quick_chat.py` | +35/−15 | 七个清理点统一停服务、关闭本例会话根的写入器、定向销毁气泡。新用例检查无关回调保留且窗口的 C++ 对象已销毁。 |
| `scripts/ci_shards.py` | +6/−2 | 保留独立进程的非零退出码，隔离快捷聊天。 |
| `tests/test_ci_workflows.py` | +2/−0 | 验证快捷聊天独立执行且文件列表完整。 |
| `.github/workflows/pr-test.yml` | +1/−1 | 同步分片说明。 |
| `docs/PETCORE-LOG.md` | +5/−0 | 登记 L249。 |
| `docs/PETCORE-LOG-INDEX.md` | +1/−0 | 提供检索入口。 |
| 本报告 | +18/−0 | 记录第三轮，未增删文件。 |

- Windows 11、Python 3.13.17、PySide6 6.12.1 运行 `python -m pytest -q tests/test_quick_chat.py tests/test_ci_workflows.py -k "bubble_cleanup or shards_keep"`，旧清理下 `assert ['other'] == []`，旧分片也失败。新实现在 3.11 和 3.13 上去掉筛选后分别 74 通过，2.79 秒和 1.48 秒。真实 Qt 事件验证了清理范围，未定位历史队列中导致原生异常的具体对象。
- `python .scratch/perf.py` 分配 675 个文件到 11 组，7 组各 1,000 次，中位数 29.730 微秒。每次 Windows 门禁多一个顺序测试进程，不更改应用常驻内存、线程、磁盘和网络行为。
- 3.13 运行 `python .scratch/third.py`，全仓 13 组退出码全 0，收集和执行 13,091 项，13,066 通过，25 跳过，最长 379.81 秒。随后 `python .scratch/stress3.py` 以同一负载方法组合 memory_trim、quiet_mode、quick_chat、chat_window_lifecycle 和 ci_workflows，三轮 CPU 100%，各 209 通过，耗时 13.15、11.26、10.02 秒。
