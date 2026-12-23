# PetCore 线程生命周期和取消（2026-12-23）

## 一、核心特性

进程、订阅和异步任务在提交结果时检查归属。停用 QQ、切换本地模型、重新连接 DSH 或取消语音和余额查询后，旧工作即使迟到也不能覆盖当前结果。Worker 写管道和语音播放不再无限阻塞调用方，截图任务按宠物合并。

参见 [DSH 订阅设计](PR-REPORT-CHAT-DSH-UX-2026-11-01.md)、[音乐读取与控制回归](PR-REPORT-PETCORE-MUSIC-THREADS-2026-12-23.md)和 [L240](PETCORE-LOG-INDEX.md)。本次不改音乐扩展。

## 二、修改文件说明

按 `git diff --numstat` 和新增文件的实际行数统计。仅报告为新增文件，未删除文件。

| 文件 | 增 / 删 | 改动及原因 |
|---|---:|---|
| `petcore/platform/worker.py` | 78 / 49 | 将写入、刷新、关闭 stdin 交给单个写线程，使阻塞写不占用退出所需的锁。 |
| `petcore/ui/ports.py` | 36 / 37 | 将定时器注册、撤销和索引清理统一放入 GUI 队列，转发进程错误，避免跨线程操作气泡。 |
| `petcore/dlc/llm_service.py` | 118 / 121 | 校验启动请求、提交进程与健康检查结果时核对代际，过期进程单独回收，保护新端口。 |
| `petcore/net/dsh.py` | 25 / 15 | 从首次连接帧起负责清理响应，按停止事件区分并发订阅，防止泄漏或误关。 |
| `petcore/ui/chat/dsh_controller.py` | 57 / 27 | 在 GUI 投递时丢弃旧连接的历史、帧、状态和错误，防止推进新游标。 |
| `petcore/account/presenter.py` | 31 / 22 | 核对 Future 身份及投递代际，取消已经离开在途表的回调。 |
| `petcore/ui/asr_channel.py` | 44 / 22 | 每次录音独享取消令牌，识别后和信号投递时再检查，阻止误发。 |
| `petcore/ui/speech_channel.py` | 32 / 5 | 给播放等待设上限，校验任务后清理，迟到的完成回调不影响下一条。 |
| `petcore/ui/screen/controller.py` | 94 / 29 | OCR 和问答按宠物共享一个执行位置，只保留最新等待项，避免重复创建线程。 |
| `petcore/contracts/screen.py` | 3 / 0 | 说明可选取消参数，保留四参数扩展兼容性。 |
| `examples/petcore-mods/ai.chat/host/runtime.py` | 8 / 2 | 两个截图回调传递取消事件，让流式生成可提前停止。 |
| `examples/petcore-mods/im.qq/host/runtime.py` | 81 / 37 | 监听、生成、发送和回写绑定启用周期，会话保持占用到发送结束。 |
| `tests/test_petcore_worker.py` | 57 / 0 | 真实子进程停读管道，验证容量、主动退出和心跳超时。 |
| `tests/test_petcore_scheduler.py` | 34 / 0 | 验证后台注册后按 owner 取消、索引回收和错误通知的 GUI 亲和性。 |
| `tests/test_petcore_local_llm_service.py` | 95 / 0 | 验证关闭早于创建进程、旧健康检查迟到、无效模型切换。 |
| `tests/test_petcore_dsh.py` | 77 / 7 | 验证重连、首帧关闭、并发订阅，回环服务允许客户端主动断开。 |
| `tests/test_petcore_balance.py` | 27 / 0 | 复现完成和命中缓存后再取消投递的窗口。 |
| `tests/test_petcore_asr.py` | 33 / 0 | 分别在最终识别中和结果排队后取消，确保不会发出完成文本。 |
| `tests/test_petcore_speech.py` | 33 / 0 | 模拟缺少终态的播放器，核对第二项可播放且不会被旧回调结束。 |
| `tests/test_petcore_screen_actions.py` | 68 / 0 | 复现连续八次截图及跨宠物并行，检查旧工作不再回退到其他引擎。 |
| `tests/test_petcore_ai_mod.py` | 21 / 0 | 确认截图取消令牌到达两个流式请求。 |
| `tests/test_petcore_qq_mod.py` | 80 / 0 | 拦住重启前的生成结果、旧 webhook 和已排队记录，覆盖发送阶段重入。 |
| `docs/INDEX.md` | 2 / 1 | 登记报告并从 DSH 条目互链。 |
| `docs/PETCORE-LOG.md` | 8 / 0 | 记录 L240 的行为、验证及未测范围。 |
| `docs/PETCORE-LOG-INDEX.md` | 1 / 0 | 增加查找入口。 |
| `docs/PR-REPORT-PETCORE-THREAD-LIFECYCLE-2026-12-23.md` | 93 / 0 | 新增本报告，保存复现条件和风险。 |

## 三、实现要点

- Worker 的 `send` 成功表示已入队。FIFO 最多等候 32 条，另有一条可处于写入中。队满或关闭时立即抛出 RuntimeError。正常退出先处理已接受的消息，再发送关闭指令。等待、终止和线程回收共享同一截止时间。
- 本地模型在校验通过后才替换在运行的进程。关闭会在锁内同时禁止后续启动、作废启动请求和摘除当前进程。系统创建进程期间若产生新的请求，旧进程返回后由其启动者回收。健康检查只能为匹配代际和进程的实例写入 API。
- QQ 生成完成后、HTTP 调用前和记录投递时都检查停止事件。DSH 以停止事件标识流，异步关闭只摘除匹配的响应。余额和 ASR 在 GUI 真正执行回调时再次检查。
- 同一宠物的新截图会通知旧任务取消，并覆盖等待项。显式声明 cancel 的处理者可协作退出。TTS 用原合成线程限时等待，按文本长度分配 60 到 600 秒，超时先使当前任务失效，再停止其播放器。GUI 停止处理事件时额外等候上限为 2 秒。

## 四、性能分析

Windows 11 10.0.26300，16 逻辑处理器，Python 3.12.10，PySide6 6.12.0。运行 `$env:QT_QPA_PLATFORM='windows'` 后分别执行 `.venv/Scripts/python .scratch/thread-audit/probe.py` 和 `.venv/Scripts/python .scratch/thread-audit/extra.py`。两个临时脚本仅在本机使用。下表给出采样方法，耗时含调度且与全仓测试并行，未作跨机器速度比较。

| 路径 | 采样方法 | 本次观测 |
|---|---|---|
| 正常消息 | 真实 Python 子进程逐条回显请求，Event 确认，1,000 次 | 往返中位 0.048 ms，最大 0.219 ms |
| 阻塞退出 | 握手后停读，先写 2,000,000 字符再填满队列，10 个新进程分别执行 shutdown(0.1) | 中位 76.685 ms，最大 82.697 ms，10 次均触发限流且返回时三个管道线程均已结束 |
| GUI 定时器 | 预热一轮，再按同一 owner 注册 10 轮各 1,000 个零延迟任务，处理至全部完成并清理延迟删除 | 每轮中位 25.729 ms，最大 29.272 ms，每轮索引均清空 |
| 余额 | 未配置服务的请求、取消、执行排队回调共 10,000 轮 | 总计 23.350 ms，旧回调投递 0 次 |
| 截图 | 阻塞首个处理者，7 次替换请求，统计原生 Qt 结果窗更新与提交 | 中位 0.383 ms，运行 1 项，等待 1 项 |

稳态每个活动 Worker 多一条写线程，空闲时等待条件变量。每次入队唤醒写线程，仍使用原管道，队列按条数限流，内存取决于编码后的消息长度。每次有效截图任务仍创建一条工作线程，每宠物至多保留当前和下一份任务数据。定时器索引随活跃任务增减，余额保留每个已访问槽位的代际。每次录音、订阅和启用 QQ 分配独立事件。GUI 跨线程投递增加事件队列操作，TTS 只在未收到完成信号时触发超时清理。无新增周期性网络、磁盘访问、常驻轮询或每次播放的看门狗线程。超时退出沿用系统进程终止操作。未测全进程内存峰值。

## 五、实机运行记录

上述 Windows 原生 Qt 探针启动真实子进程，另让异常进程输出无效 JSON 并以 4 退出。错误和异常退出通知都在 QApplication 所属线程执行。另从后台注册 1,000 个单次定时器，GUI 随后撤销 owner 并重新使用。在不采集桌面内容的条件下，用本地事件控制截图回调，读取隐藏的真实结果窗消息，最终只出现最后一项。输出摘录如下。

```text
Windows-11-10.0.26300-SP0 16 3.12.10 6.12.0 windows llama-server on PATH False
owner/timer 0 0
cancelled callbacks delivered 0
GUI notices [True, True]
queue full 10 threads exited by return 10
clean exit True
calls ['0', '7'] display ['7']
```

## 六、测试与验证

先运行新增测试复现问题。修复前能观察到关停后仍启动、API 地址被旧探针改回、QQ 重启后发送旧消息、写入线程无法返回、旧历史回流、连接残留、1,000 个句柄未清理、后台通知、已取消文本和余额回调到达、八次识别同时进入及语音第二项无法开始。另补充无效模型切换的失败用例，确认有效进程能继续启动。

- `python -m pytest -q --tb=short` 传入表中 10 个测试文件，以及 `tests/test_petcore_{screen_ask,refactor_final,ports_thread,dlc_ui,ai_reply_voice,mods_reload,reminder_ports,architecture}.py` 展开的 8 个文件。278 passed in 32.36s。
- `python .scratch/thread-audit/load.py` 启动 16 个低优先级计算进程，三轮开始时 CPU 均为 100%。每轮从上表的 10 个文件筛选新增 20 项，全部通过，用时 9.80、6.25、6.49 秒。
- `python .scratch/thread-audit/full.py` 按 `python -m pytest --collect-only -q` 的 650 个文件分为 8 组，每组独立运行 `python -m pytest -q -p no:cacheprovider --tb=short` 并保存 JUnit XML。使用 offscreen，WebM 生命周期和低优先级预热分别隔离，只有 test_petcore_net.py 子进程设置 NO_PROXY 为一个空格，以隔离 Windows 系统代理对模拟路由的干扰。未改系统设置。
- 8 组共完成 12,377 项，均正常退出。分组启动后补了无效模型切换用例，单独重跑 `python -m pytest -q tests/test_petcore_local_llm_service.py`，6 项通过。`python .scratch/thread-audit/verify-final.py` 用该文件新结果替换原 5 项并逐项核对最终收集清单，共 12,354 通过、24 跳过、缺失 0、多出 0。
- `.venv/Scripts/ruff check . --exclude artifacts` 和 `git diff --check` 通过。

## 七、已知限制与后续

本机 PATH 未发现 llama-server。模型进程测试使用临时模型文件和 Python 子进程，DSH 与 webhook 使用本地回环，QQ 出站、余额服务、录音和播放器使用隔离替身。未接入真实账号、发送 QQ 消息、采集麦克风、验证模型推理或播放真实音频。未在 macOS、Linux 和打包产物上复测。

## 八、风险与回滚

停止无法撤销已经交给 HTTP 服务的请求。同步 OCR 若不支持取消，新任务需等它返回。超长语音可能触发播放上限。Worker 队列已满时调用者需处理失败，禁止盲目重发有副作用的请求。没有配置格式变化或数据迁移，回滚时同步还原表中实现、扩展及测试并重启进程。
