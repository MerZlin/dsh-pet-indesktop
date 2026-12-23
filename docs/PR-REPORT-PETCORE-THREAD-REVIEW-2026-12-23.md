# PetCore 第三轮线程及扩展生命周期审计（2026-12-23）

基线：`a40767d5a729e61af7a9f4109d79c64f18bd2990`，分支 `feat/petcore-vpet-architecture`。
承接 [L240](PR-REPORT-PETCORE-THREAD-LIFECYCLE-2026-12-23.md)、[L241](PR-REPORT-PETCORE-ASYNC-OWNERSHIP-2026-12-23.md) 和 [L242](PR-REPORT-PETCORE-ROOT-BACKUP-2026-12-23.md)。本批不改配置 schema、不修改主分支 pet 产品代码。

## 一、核心特性

现场复现 22 个测试失败（含参数化用例）：旧 Qt 定时器在取消后仍触发、部分启动扩展留下运行资源、并发建立两个记忆单写者、停用及换源后继续应用镜像、旧行程计时器与草稿抢占新任务、重载及反复重试绕过后台线程预算。音频与窗口源不仅拒绝覆盖，也会在卸载后结束空闲线程或等待阻塞的调用实际返回。播放控制不自动重发；裸 Python 线程无法安全强杀。

## 二、修改文件说明

代码和测试按工作树 `git diff --numstat`：

| 文件 | 增删 | 修改原因 |
|---|---:|---|
| `examples/petcore-mods/ai.agent/host/runtime.py` | +20/−10 | 全进程同 owner 读取槽；旧 worker 阻塞时重载只安排重试。 |
| `examples/petcore-mods/ai.chat/host/runtime.py` | +32/−5 | 普通、快捷、视觉按槽允许一个替代请求（活线程上限 2）；停用后拒绝提交，繁忙返回可见错误。 |
| `examples/petcore-mods/fun.travel/host/runtime.py` | +36/−18 | 定时器按宠物代际撤销，草稿按取消令牌核对身份；阻塞草稿不再叠加线程。 |
| `examples/petcore-mods/media.music/host/__init__.py` | +4/−1 | 在装配边界注入进程级任务配额，运行期模块保持零宿主包依赖。 |
| `examples/petcore-mods/media.music/host/now_playing.py` | +71/−20 | SMTC 单请求占用、显式重试硬上限、退役线程跨重载仍计入预算；诊断 reader 跟随生命周期。 |
| `examples/petcore-mods/media.music/host/runtime.py` | +12/−3 | 启动/关闭音频与窗口源、诊断 reader；播放控制跨重载互斥。 |
| `examples/petcore-mods/media.music/host/sampling.py` | +78/−30 | 单源不覆盖在飞请求，关闭唤醒等待者；音频 COM 缓存在归属线程释放。 |
| `examples/petcore-mods/media.music/host/settings_page.py` | +1/−7 | 诊断读取器改由运行时共用生命周期管理。 |
| `examples/petcore-mods/media.music/host/worker_admission.py` | +15/−0 | 新增纯运行期注入接口，避免突破架构 import 守卫。 |
| `examples/petcore-mods/tool.file-reader/host/runtime.py` | +14/−2 | 跨重载限制网络请求；拒绝时取消进度定时器并恢复忙标志。 |
| `examples/petcore-mods/tool.weather/host/runtime.py` | +11/−4 | 跨重载单飞；拒绝时恢复忙标志并明确提示。 |
| `examples/petcore-mods/voice.chime/host/runtime.py` | +9/−8 | 跨重载限制预合成 worker，旧合成返回后才能重新预热。 |
| `petcore/mods/feature.py` | +24/−9 | 部分启动失败时执行 stop 并撤销端口所有权；重复 owner 先卸载旧实例。 |
| `petcore/mods/workers.py` | +14/−8 | 按 owner 记活线程集合，默认单飞，可明确给 2 个替代槽；仅实际结束后回收。 |
| `petcore/ui/memory_service.py` | +70/−43 | 记忆 Store 创建/在途登记加锁，关闭/换源后的外部结果不再应用。 |
| `petcore/ui/ports.py` | +41/−8 | QTimer 仍归 GUI；任务许可同步撤销，旧 timeout 即使已送达也不执行。 |
| `petcore/ui/settings/credits_job.py` | +24/−10 | 同根缓存刷新单飞、全局任务集合上锁、退出共享绝对截止时间。 |
| `tests/test_petcore_agent_mod.py` | +37/−0 | 阻塞 reader 期间重载，拒绝第二个 worker，旧读取结束后重试。 |
| `tests/test_petcore_ai_mod.py` | +35/−0 | 阻塞的普通/快捷请求第三次提交被拒绝。 |
| `tests/test_petcore_chime_mod.py` | +22/−0 | 预合成阻塞跨重载只保留一个线程。 |
| `tests/test_petcore_credits_job.py` | +23/−0 | 关闭再打开不能同时刷新同一数据根。 |
| `tests/test_petcore_feature.py` | +28/−0 | 部分启动异常触发 stop 与定时器撤销。 |
| `tests/test_petcore_file_reader_mod.py` | +30/−0 | 停用后新 runtime 无法绕过在飞请求。 |
| `tests/test_petcore_memory_service.py` | +97/−0 | 关停、换源迟到、并发 Store 建立均复现及回归。 |
| `tests/test_petcore_music_bounded_diagnostics.py` | +74/−0 | 单源忙与关闭、重载归属；测试释放阻塞源后等待退出以消除跨用例污染。 |
| `tests/test_petcore_music_mod.py` | +39/−0 | 重载时旧播放指令仍占用，停止扩展关闭诊断 reader。 |
| `tests/test_petcore_music_smtc_timeout.py` | +48/−0 | 并发读取、反复 reset、重载活线程预算。 |
| `tests/test_petcore_scheduler.py` | +17/−0 | 真实 Qt 已送达 timeout 在 cancel 或 cancel_owner 后不能执行。 |
| `tests/test_petcore_travel_mod.py` | +61/−0 | 已取消行程计时器、过期草稿回调不可改写新任务。 |
| `tests/test_petcore_weather_mod.py` | +29/−0 | 旧 weather worker 阻塞时新 runtime 不启动。 |

文档：本报告新增，`docs/INDEX.md` 登记，`docs/PETCORE-LOG.md` 与 `docs/PETCORE-LOG-INDEX.md` 各增加 L243。

## 三、性能分析

Linux 云端 Python 3.12.16、PySide6 6.11.3、9 个逻辑 CPU，QT_QPA_PLATFORM=offscreen。真实 QApplication，以同一进程从 HEAD 读取旧 ports 模块，每轮登记 1000 个零延迟回调、处理 Qt 事件至全部执行，检查索引释放；预热 1 轮后各 5 轮。运行 `.scratch/thread-audit-round3/bench.py`（补丁附带的独立验证脚本）。基线中位数 94.761 ms/1000，样本 68.639、113.408、88.943、123.037、94.761 ms；修后中位数 54.502 ms/1000，样本 102.434、64.121、49.161、47.240、54.502 ms。背景任务并行，受共享 CPU 调度影响较大，不能据此宣称产品速度提升。1 个工作线程阻塞时，10000 次拒绝新任务共 23.145 ms。无新增轮询、磁盘访问或网络请求。

稳态每个定时器多一项临时许可映射和短锁，单次执行或取消后释放。批量 owner 取消按当前活定时器线性扫描。进程级任务表只为实际存活线程保留引用，并在下一次申请时回收；普通/快捷/视觉各宠物每类别最多 2 条，旅行、天气、文件解读、报时、Agent、同根致谢刷新等各自最多 1 条，音频和窗口源各 1 条，SMTC 每种 reader 跨重载最多 4 条。SMTC 正常自动重试最多退役 2 条，显式重试最多多占 1 条；只有旧线程结束后才腾出名额。未测全进程 RSS 或真实播放器采样延迟。播放控制与设置页诊断线程的最终新增回归未另测独立时延。

## 四、实机运行记录

云端 Linux 的真实 QTimer 信号、QApplication 离屏事件循环和 Python 线程 Event 闸门运行，而非 Windows 原生桌面。用户电脑未挂载授权，不采集真实屏幕、发送消息或读取真实记忆，所有网络/COM 回调使用隔离替身，仅临时目录存储。首次 9 个、第二批 5 个、第三批 3 个、第四批 3 个、第五批 2 个新增用例在各自修复前均失败。修复后退出前的原生音频缓存释放只以源码路径和 Python 线程退出验证，未能验证实际 Windows COM、macOS Apple Events、Linux MPRIS 播放器。

## 五、测试与验证

- 早期关联套件 731 passed、2 skipped（98.27s），随后新增音乐源卸载修复；该数值不是最终全量。
- 最终音乐及 Core 架构套件 254 passed（16.00s）。
- 最终组合套件（scheduler、feature、memory、travel、weather、file-reader、mods reload、speech、ports thread、worker、DSH、ASR、LLM、balance、screen actions、QQ、AI、Agent、chime、credits、roots、pack download、architecture、docs、整套 music 与 PR 报告纪律）1187 passed、2 skipped，100.66s；此数量包含上述部分套件和新增用例，不重复累计。
- 最终版新增 22 项，9 个低优先级计算进程并行运行三轮，均 22 passed；pytest 耗时 5.75s、4.59s、6.93s（含启动及夹具 9.16s、6.37s、9.10s）。命令：`.scratch/thread-audit-round3/load.py`。
- 日志索引与 PR 报告纪律检查 451 passed（1.77s）。
- 全仓收集在后续新增用例前正常收集 12,389 项。尝试八组全仓执行（3 组并发），发现多处失败且部分分组加载的代码是后续修正前的快照；为避免将混合版本结果误报为最终结果，未等待全部分组完成并停止本轮。尚无最终全仓通过证据，不能将失败一律归因于缺失素材。云端未检出全部角色 WebM，尚需本机完整工作树及三平台验证。未修改架构守卫或跳过其断言。
- Ruff 全部 PetCore、示例 mod 和 tests 通过；git diff --check 通过。

## 六、风险与回滚

限流时请求明确拒绝或旅行按既有离线分支结算；已经进入系统或网络接口的请求无法撤回；记忆已经开始的单写者提交仍可能结束。活线程若永不返回会暂时占用预算，关闭/重载不会用新线程绕过限制。当前不提交、不推送，须在目标平台跑完整套件和实机后再合并；回滚同步撤销本报告列出的产品、用例与日志文件。

## 七、L244 本机复核与补修（2026-12-23）

前六节保留 Dot 在 Linux 上的原始审计记录。以下为 Windows 本机独立复核，覆盖补丁及追加修复。基线为 `a40767d5`，原补丁的 22 个新增用例在未改产品代码时全部失败，在隔离的补丁副本中全部通过。对照实验又确认了六处遗漏。旧音乐页面迟到派发导致新一代无法接单是引入进程级限额后新增的回归，其余五项在基线也能复现。

### 修改文件说明

下列增删统计为相对基线的最终合计，与第二节重复的行以此处为准。其余文件沿用第二节。新增本报告及 `worker_admission.py`，没有删除文件。

| 文件 | 增删 | 补修内容和原因 |
|---|---:|---|
| `petcore/interop/memory.py` | +7/−2 | 角色 ID 保留全长，超过 64 字符时使用带前缀的 SHA-256 摘要目录，避免相同前缀的角色共用一张卡。 |
| `petcore/ui/memory_service.py` | +122/−66 | 提交时记录导入开关和来源，读前和应用时核对。关停后拒绝新写入、会写回的召回和提示词渲染。旧数据迁移标记按目录键分开。 |
| `petcore/mods/feature.py` | +36/−11 | 装载时给扩展单独的调度入口。撤销时也停止 Webhook 与子进程，覆盖启动、清理均失败的情况。 |
| `petcore/ui/ports.py` | +62/−8 | 调度器共用 Qt 桥和计数器，自动绑定扩展，退役后拒绝旧入口的新登记。Worker 通知适配器转发有界停止。 |
| `examples/petcore-mods/media.music/host/audio_sessions.py` | +13/−3 | 底层设备枚举在实际退出前继续占用唯一名额，超时不自动重试。 |
| `examples/petcore-mods/media.music/host/runtime.py` | +30/−6 | 停止控制线程时作废旧代际，重启不撤回旧循环的退出请求。 |
| `examples/petcore-mods/media.music/host/settings_page.py` | +21/−10 | 限制外层等待线程，页面销毁和扩展重启均拦截旧控制和回显。 |
| `tests/test_petcore_memory_service.py` | +172/−0 | 两个角色串行排队时关闭导入，检查停止后的落盘内容，并验证两条长 ID 与原短目录互不污染。 |
| `tests/test_petcore_mods_reload.py` | +53/−0 | 启动真实子进程和回环监听，验证清理异常后两者均已停止，旧定时器不能影响新任务。 |
| `tests/test_petcore_music_audio_device.py` | +25/−0 | 卡住端点枚举，超时后拒绝重复调用，释放后可以再次枚举。 |
| `tests/test_petcore_music_mod.py` | +75/−0 | Qt 排队点击跨页面释放、运行时重启，验证旧指令不发送且后续可接单。 |
| `docs/INDEX.md` | +1/−0 | 列入 PR 报告存档。 |
| `docs/PETCORE-LOG-INDEX.md` | +2/−0 | 索引两轮变更。 |
| `docs/PETCORE-LOG.md` | +14/−0 | 分开记录原始验证和 Windows 复核。 |
| `docs/PR-REPORT-PETCORE-THREAD-REVIEW-2026-12-23.md` | +128/−0 | 新增两轮审计与本地验证结果。 |

### 性能分析

Windows 11 x64 10.0.26300、16 逻辑处理器、Python 3.12.10、PySide6 6.12.0，`QT_QPA_PLATFORM=windows`。执行本地探针 `python .scratch/threads244/bench.py`，预热一次，再用 `perf_counter_ns` 记录五轮中位数。全仓测试同时运行，数据用于说明数量级。

| 路径 | 每轮次数 | 中位耗时 |
|---|---:|---:|
| 采集四项记忆来源配置 | 10,000 | 18.026 ms |
| 创建短 ID / 128 字符 ID 的 MemoryStore 对象，不含迁移 | 各 10,000 | 104.514 / 90.404 ms |
| 关闭后拒绝 remember | 10,000 | 1.776 ms |
| 通过同一个扩展入口登记后按 owner 撤销，并处理 Qt 事件 | 1,000 个定时器 | 4.420 ms |
| 端点枚举阻塞时拒绝重复请求 | 10,000 | 16.792 ms |

每个活跃扩展多一个共享桥的调度器视图，每个在途同步持有一份四字段快照，随卸载和任务完成释放。每批定时器撤销后残留 owner 和回调执行数均为 0。长 ID 摘要在创建存储对象时计算，原目录不扫描、不搬迁。补修没有新增周期性轮询、网络请求或磁盘写入路径。停止时按需关闭监听和子进程，Worker 的等待预算为 0.5 秒。设备枚举只在打开页面或手动刷新时请求，等待和枚举各最多一条，阻塞释放后实测枚举线程数从 1 降到 0。未测长期 RSS。

### 实机运行记录

- Windows 原生 Qt 运行 `python .scratch/threads244/probes.py ../..`，临时数据、真实 Qt 事件队列、子进程和本机回环端口。导入读取时开关记录由 `[True, False]` 变为 `[True]`，第二角色提示不再含测试事实。关停写入返回 `False False`，重开未见迟到记录。长 ID 测试输出 `cross_read False`。
- 扩展启动及停止均抛异常时输出 `callbacks [] live_process False`，回环服务器已撤销。模拟阻塞枚举，六次销毁页面后外层等待线程为 0、受阻枚举为 1。模拟切歌的旧页面结果为 `late_action []`，新控制线程接单返回 `True`。
- Windows 真实设备枚举一次输出 `actual_endpoint_count 1 elapsed_ms 82.23`、`remaining_audio_threads 0`。测试未向实际播放器发送命令，未使用真实账号，未在 macOS 或 Linux 原生桌面验收。

### 测试与验证

- 六项新增复现在仅应用原补丁时均失败，修复后通过。另加同一运行时重启用例。Windows Qt 下按新增测试函数筛选，`29 passed, 365 deselected in 3.97s`。
- Windows 离屏全仓用本地脚本 `python .scratch/threads244/full.py` 先 `python -m pytest --collect-only -q`，再按文件分八组执行 `python -m pytest -q -p no:cacheprovider --tb=short --junitxml=…`。五组常规用例，网络、WebM 生命周期、低优先级预热各独立一组。网络组进程单独设置 `NO_PROXY` 为一个空格以隔离系统代理。650 个文件恰好各分配一次，八组退出码均为 0，JUnit 统计与收集数相同。共 12,434 项，12,410 通过、24 跳过、0 失败。跳过项包括平台、显示环境、符号链接权限、素材和可选依赖。
- 执行 `python .scratch/threads244/load.py`，启动 16 个低优先级计算进程，按文件复跑本次涉及的全部 15 个测试文件三轮。各轮开始时 CPU 占用分别为 100.0%、100.0%、100.0%，每轮 394 通过，用时分别为 42.94、34.43、34.48 秒。
- `python -m ruff check pet tests petcore examples/petcore-mods`、`python -m ruff check . --exclude artifacts` 与差异检查通过。直接扫描全部目录时，未跟踪的 `artifacts/` 有 71 个已有诊断，本次不修改这些本地产物。

### 数据兼容与限制

64 字符以内的原目录沿用。因历史共用目录无法可靠拆分，原截断目录保持不动，长 ID 的角色不自动导入其中内容。已进入底层调用的操作可能完成，无法强制终止卡死的系统接口。撤销先阻止后续派发，仍在运行的枚举继续占用名额，直至返回。
