# PetCore 延迟任务与文件归属（2026-12-23）

## 一、核心特性

基线为 `bf831a69`。修复七个竞态，另补上旧素材包下载完成信号已经进入 Qt 队列、重试后仍能显示旧包导入按钮的窗口。未改变配置键、目录格式、素材包索引格式或扩展回调签名。

关联[存储与素材包](PR-REPORT-STORAGE-THANKS-PACKS-2026-11-01.md)、[线程生命周期](PR-REPORT-PETCORE-THREAD-LIFECYCLE-2026-12-23.md)和 [L241](PETCORE-LOG-INDEX.md)。

## 二、修改文件说明

按 `git diff --numstat` 统计已有文件。新增报告单独计行，未删除文件。

| 文件 | 增 / 删 | 改动与原因 |
|---|---:|---|
| `petcore/ui/settings/roots_job.py` | 53 / 17 | 以同一把锁裁决取消或提交，检查旧线程是否仍存活。拆开主动取消和销毁时断开信号，保留真实终态。 |
| `petcore/ui/settings/pages_core.py` | 18 / 7 | 等待搬迁任务收尾再开放入口，丢弃失效任务的进度、错误和完成通知。 |
| `petcore/net/stream_download.py` | 56 / 6 | 共用目标路径占用表，阻塞读取和摘要计算后复查取消，避免两个写入者共用临时文件。 |
| `petcore/net/packs.py` | 25 / 2 | 整包与分片统一预占，覆盖缓存、分段、单流回退、装配和清理，缩小提交前的取消窗口。 |
| `petcore/net/dlc.py` | 23 / 20 | 让直连的多文件模型下载及本地复制也遵守同一目标约束，补上本地摘要后的取消检查。 |
| `petcore/ui/settings/pack_download.py` | 24 / 4 | 按信号来源核对当前任务，避免重试时显示旧进度、错误和导入入口。 |
| `petcore/ui/screen/controller.py` | 40 / 14 | 每次注册分配独立对象，撤销关联的执行项和等待项，防止卸载后调用旧引擎。 |
| `examples/petcore-mods/ai.chat/host/runtime.py` | 54 / 23 | 排队前登记视觉请求，按启用周期过滤回调，普通与快捷聊天首段动画走请求校验。 |
| `petcore/ui/chat/dsh_controller.py` | 78 / 22 | 串行处理发送、审批、取消和新建会话，限定队列长度，重连时丢弃旧命令。 |
| `petcore/ui/chat/dsh_view.py` | 10 / 15 | 新会话复用同一发送队列，在 GUI 更新按钮并说明繁忙时操作未提交。 |
| `petcore/ui/settings/page_dlc.py` | 8 / 3 | 后台信号只通知刷新，GUI 从模型服务取当前快照，避免显示过期状态。 |
| `tests/test_petcore_roots.py` | 93 / 0 | 在校验和提交两个阶段取消，覆盖旧线程未退时第二次启动。 |
| `tests/test_petcore_pack_download.py` | 51 / 0 | 同一目标跨入口竞争、路径别名和摘要完成时取消，检查续传与重试内容。 |
| `tests/test_petcore_settings_assets_links.py` | 29 / 0 | 复现旧完成信号排队后重新下载，核对真实导入按钮状态。 |
| `tests/test_petcore_screen_actions.py` | 56 / 0 | 覆盖排队的 OCR 注销后重注册、正在运行的截图问答卸载。 |
| `tests/test_petcore_ai_mod.py` | 51 / 0 | 覆盖排队后重启扩展、两条流式回复取消后的首段动画。 |
| `tests/test_petcore_dsh.py` | 121 / 0 | 阻塞首条命令，核对容量、取消次序、跨连接清队列与新建会话时的拒绝策略。 |
| `tests/test_petcore_dlc_ui.py` | 26 / 1 | 从服务发布快照触发原测试，再现停止后才投递的旧 running 事件。 |
| `docs/INDEX.md` | 2 / 1 | 登记报告并从存储下载条目互链。 |
| `docs/PETCORE-LOG-INDEX.md` | 1 / 0 | 登记 L241 和检索关键词。 |
| `docs/PETCORE-LOG.md` | 8 / 0 | 保存变更目的、验证结果与边界。 |
| `docs/PR-REPORT-PETCORE-ASYNC-OWNERSHIP-2026-12-23.md` | 99 / 0 | 新增本报告，记录复现方法、实测数字和回滚范围。 |

## 三、实现要点

1. 搬迁复制结束后和校验结束后均检查取消。取消先取得状态锁时，禁止写指针和清理日志。提交先取得状态锁时，取消返回失败，界面等待真实结果。文件操作在锁外进行，避免 GUI 等待磁盘。取消保留已复制的目标文件。
2. 每次下载一次性占用规范化的目标与对应 `.part`，分片包同时占用分片。锁只保护占用表，网络和哈希不持锁。冲突时立即报忙，不发请求、不自动重试。旧任务退出后通过 finally 释放，再次下载可使用原来的断点。不再由多个退役任务同时清理同一份文件。
3. 截图任务记住实际参与的注册对象。注销后撤掉相关等待项，运行项置取消并作废结果代际，停止后续引擎回退。同名重注册不会复活旧任务。AI 在抓图任务排队前创建请求事件，抓图前后、准备消息后和 GUI 投递时均有校验。停用还会清空忙碌状态和旧冷却时间。
4. 每个 DSH 控制器按 FIFO 处理出站命令。最多 1 条执行、8 条等待，其中最后一个等待位置专供取消。新建会话排在已接受命令之后，从排队到 GUI 确认结果期间拒绝新的出站操作。重连会作废旧队列，正在执行的请求返回后才处理新连接的命令。网络调用不持队列锁。
5. 素材下载控件按发送者检查当前任务，模型页则在 GUI 刷新时重新查询服务。两条路径都覆盖后台已经结束、信号还没投递的情况。

## 四、性能分析

Windows 11 10.0.26300，16 个逻辑处理器，Python 3.12.10，PySide6 6.12.0。以 `$env:QT_QPA_PLATFORM='windows'` 运行 `.venv/Scripts/python .scratch/thread-followup/probe.py`。下表为本机临时探针用 perf_counter 测得的端到端耗时，测量时全仓测试并行运行。

| 路径 | 样本与方法 | 中位耗时 | 最大耗时 |
|---|---|---:|---:|
| 搬迁取消 | 10 个临时目录，各有 1 MiB 文件和空 JSON 对象，末段复制进度到达后取消，计至线程结束及 GUI 消费 | 4.286 ms | 9.730 ms |
| 搬迁成功 | 相同内容，10 个独立目标，含指针和日志写入 | 8.641 ms | 10.261 ms |
| 目标占用 | 同一单文件目标，含两次路径解析，取得并释放 1,000 次 | 0.776 ms | 2.104 ms |
| 下载冲突 | 旧流阻塞并已取消，100 次同名整包请求 | 0.700 ms | 1.976 ms |
| 命令入队或拒绝 | 回环服务阻塞第一条，连续提交 100 条，7 条等待、93 条报忙 | 0.002 ms | 0.034 ms |

- 无任务时不新增轮询、网络、定时器或常驻线程。每次下载解析目标与临时路径会触发文件系统查询，索引按活跃路径数增长，释放后实测为 0。没有新增文件副本、持久化日志或网络重试。
- 搬迁增加短时状态锁及上个线程的引用。截图任务按候选引擎保存注册引用，注销时扫描在途宠物，保留每宠物一运行一等待的上限。AI 每个启用周期增加一个事件，视觉请求事件提前创建。模型刷新每次读取一次进程内快照。
- DSH 由每条命令一个线程改为队列有工作时启动一条线程，空队列退出。额外内存按待发消息及上下文字节数增长，队列按条数设限。未测进程总内存峰值。

## 五、实机运行记录

运行上一节探针与 `.venv/Scripts/python .scratch/thread-followup/qtprobe.py`。两份脚本放在本机临时目录。使用真实 Windows Qt 事件循环、临时文件和本机 HTTP 服务，未读写用户配置。阻塞下载的 100 次冲突只观察到原始请求。释放后再下载 5 MiB 用时 70.823 ms，摘要与原始字节相同。阻塞 DSH 端点后，服务端按下列顺序收到消息和取消。

```text
pointer/journal False False
pointer/journal True True
retry 70.823 ms size 5242880 digest True owners 0
senders 1 busy 93
server received ['0', '1', '2', '3', '4', '5', '6', '7', '/pet/cancel']
```

用临时配置构建真实设置页和素材行。点击取消后，数据和缓存目录按钮在后台退出前保持禁用，收尾后恢复。用已校验的本地素材缓存触发真实下载任务，取消后旧完成事件没有显示导入按钮，重新执行后正常显示导入按钮及对应角色 ID。模型服务发布 25 次后台状态后立即停止，逐次核对标签和按钮。截图端口与聊天 API 使用计数替身，50 次排队后停用再启用，三个计数依次为抓图、请求和写记录。

```text
move cancelled True buttons during False False
buttons after True True pointer False
stale import hidden True
new import visible True character big_blue_fat_fish
model after 25 cycles 状态：未运行 stop enabled False
stale look 50 cycles 0 0 0
```

## 六、测试与验证

- 首轮 7 项搬迁、下载与截图注销回归在改动前全部失败。随后 6 项覆盖延迟抓图、首段动画、DSH 与模型状态的回归也先失败。另复现新会话越过发送和已排队素材完成事件回流，合计 15 项。
- 扩展组合首轮 328 通过、1 失败。无 DSH 客户端时同步报错会过早恢复审批按钮，保留该分支原有行为后再加入素材行回归。最终 `python -m pytest -q --tb=short` 运行本表 7 个测试文件，另加 `test_petcore_{chat_ui,screen_ask,dlc_download,local_llm_service,architecture,mods_reload}.py` 展开的 6 个文件，330 通过，用时 37.62 秒。另跑 DSH 持久化与界面、聊天视图和动画、主动识屏、调度与分段下载等 13 个关联文件，215 通过，用时 21.49 秒。
- `python .scratch/thread-followup/load.py` 启动 16 个低优先级计算进程，三轮开始时 CPU 均为 100%。每轮运行新增 15 项，全部通过，分别用时 4.60、4.63 和 6.84 秒。
- `python .scratch/thread-followup/full.py` 对 pytest 收集的 650 个文件运行 8 组独立的 `python -m pytest -q -p no:cacheprovider --tb=short`。Qt 使用 offscreen，WebM 生命周期和低优先级预热单独分组。仅 test_petcore_net.py 的子进程将 NO_PROXY 设置为一个空格，隔离系统代理对模拟路由的干扰，未改系统配置。`python .scratch/thread-followup/verify.py` 将各组 JUnit XML 与最终收集清单逐项比对，12,395 项中 12,371 通过、24 跳过、失败 0、遗漏 0、多出 0。
- `.venv/Scripts/ruff check . --exclude artifacts` 和 `git diff --check` 通过。

## 七、已知限制与后续

仅在 Windows 实机运行。未做 macOS、Linux 原生验收或重新打包。未采集桌面、使用真实账号、下载外部模型、调用真实 DSH 或运行模型推理。HTTP 覆盖限于本机回环，AI 与识别引擎使用隔离端口。已交给操作系统的网络请求无法撤回，同步 OCR 若不检查事件仍需等它返回。

## 八、风险与回滚

路径占用只在进程内有效，不能协调其他应用同时改写。目录指针与日志沿用两次独立写入，提交边界解决取消互斥，不能保证断电时两个文件同时落盘。过载和会话切换期间的 DSH 操作需要用户稍后重试。回退时一并恢复表中的运行代码、AI 扩展与回归测试后重启，不涉及配置迁移。若已完成搬迁，应保留当前有效的目录指针和文件。
