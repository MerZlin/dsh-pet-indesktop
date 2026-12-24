# PetCore 本地 Webhook 重启与 Qt 定时器实测（2026-12-24）

基线 `c4d07ca1`，分支 `feat/petcore-vpet-architecture`。接续[线程与扩展生命周期复核](PR-REPORT-PETCORE-THREAD-REVIEW-2026-12-23.md)，记录见[开发日志 L245](PETCORE-LOG.md#l245-本地-webhook-重启与-qt-定时器回归2026-12-24)。

## 一、核心特性

在 Linux 和 macOS 上，QQ 互通收到过本地 POST 后，停用再立即启用有时无法继续收信。旧监听器已关闭，已接受的连接仍可能处于 `TIME_WAIT`。现在允许在这两个系统上重新绑定原地址，保留仅监听 `127.0.0.1`、令牌认证和活动监听互斥。Windows 继续关闭地址复用。

## 二、修改文件说明

`git diff --cached --numstat` 共 7 个文件，新增本报告，未删除文件。

| 文件 | 增删 | 目的 |
| --- | --- | --- |
| `petcore/net/webhook.py` | +4 / −1 | 在创建服务器时按平台决定地址复用，显式关闭端口共享，避免重启时丢失监听。 |
| `tests/test_petcore_webhook.py` | +35 / −0 | 建立真实 TCP 连接，读到服务端 EOF，检查同时监听失败、原端口重启成功并收到第二次 POST。 |
| `tests/test_petcore_mods_reload.py` | +6 / −3 | 显式投递排队的 Qt 元调用，连续断言两个、一个、零个定时器，消除桌面事件队列对断言的影响。 |
| `docs/PETCORE-LOG.md` | +7 / −0 | 在 L245 记录验证范围及限制。 |
| `docs/PETCORE-LOG-INDEX.md` | +1 / −0 | 增加按平台与定时器检索的入口。 |
| `docs/INDEX.md` | +1 / −0 | 在报告存档登记本次实测。 |
| `docs/PR-REPORT-PETCORE-WEBHOOK-RESTART-2026-12-24.md` | +52 / −0 | 新增三端对照、压力和本地打包记录。 |

## 三、实现要点

`ThreadingHTTPServer` 在绑定前读取 `allow_reuse_address`，仅 `linux` 和 `darwin` 置为真。`allow_reuse_port` 固定关闭。定时器变更仅影响测试，使用 `QCoreApplication.sendPostedEvents(None, QEvent.Type.MetaCall)` 同步处理当前线程的排队调用，Qt 调度器和扩展运行逻辑保持原样。

## 四、性能分析

本地探针 `python .scratch/verify244/rebind.py` 每轮启动动态端口、尝试重复绑定、POST、停止，再计时同一端口 `start()` 并验证新监听器响应。各端每版各 12 轮。隔离副本用 `USE_FIX=1` 加载待合入的同一实现。时间为补丁后启动中位数，不含停止与 HTTP 请求。

| 环境 | 原版重启失败 | 补丁后失败 | 补丁后拒绝重复监听 | 重绑中位数 |
| --- | ---: | ---: | ---: | ---: |
| Windows 11 26300，Python 3.12.10，Qt 6.12.0 | 0/12 | 0/12 | 12/12 | 1.584 ms |
| VMware Ubuntu 24.04.5，Python 3.12.3，Qt 6.11.3 | 9/12 | 0/12 | 12/12 | 1.805 ms |
| VMware Intel macOS 15.8.2，Python 3.12.16，Qt 6.12.0 | 12/12 | 0/12 | 12/12 | 1.822 ms |

每次创建监听器，Linux 和 macOS 各增加一次 `setsockopt(SO_REUSEADDR)`。每个请求和空闲时均不增加操作，没有新增外部请求、磁盘写入、定时器或常驻线程。正式工作区另跑 Windows 12 轮，输出 `cycles 12 duplicate rejected 12 restart errors 0 ms 1.416`。

Windows 执行 `python .scratch/webhook245/probe.py`，预热后连续 12 次启动、POST、停止并回收 Python 对象。第 1、6、12 轮的 `tracemalloc` 在用量为 784、5654、9704 字节，末轮峰值 56574 字节。第 1 至 12 轮在用量增加 8920 字节，三个采样点额外活动线程均为 0。短样本含客户端与探针开销，无法据此判断长期内存趋势。

## 五、实机运行记录

- Ubuntu 原版先运行 `python -m pytest -q -k restarts_on_same_port` 加载新增测试，报 `OSError: [Errno 98] Address already in use`。macOS 对照探针报 errno 48，两端都观察到 `TIME_WAIT`。补丁后三端本地 OneBot HTTP 回环通过，旧请求返回后新会话仍能收信。未向真实 QQ 联系人发消息。
- Ubuntu xcb 原版组合中 `test_scheduler_cancel_owner_stops_timers` 一次 `processEvents()` 后得到 `assert 0 == 2`。应用两个补丁后，Webhook、QQ、扩展重载及扩展管理组合在 Ubuntu 连续三轮各 31 通过，Windows 31 通过。macOS 验证了监听修复和本机回环，未重跑 Qt 组合。三个文件逐一核对与隔离副本相同。
- Windows 首次定向运行中，旧用例的错误路径请求出现一次 `WinError 10053`。原样复跑 41 通过。用 `probe.py` 直连回环，对每版分别发送 200 次错误令牌、200 次错误路径和 200 次有效请求。基线两类拒绝各有一次连接中断，补丁版各返回 200 次预期错误码。有效请求均 200/200 成功。拒绝请求的偶发中断在基线上也存在，本次没有改动拒绝路径。

## 六、测试与验证

- Windows 原生 Qt 执行 `python -m pytest -q tests/test_petcore_webhook.py tests/test_petcore_qq_mod.py tests/test_petcore_mods_reload.py tests/test_petcore_feature.py tests/test_petcore_scheduler.py --tb=short`，复跑 41 通过，用时 7.40 秒。`python .scratch/webhook245/load.py` 启动 16 个低优先级计算进程，三轮开始均采样到 CPU 100%，各 41 通过，用时 8.05、8.04、7.79 秒。结束后全部回收。
- Windows 离屏全仓 `python .scratch/webhook245/full.py` 先执行 `python -m pytest --collect-only -q`，再将 650 个文件各分配一次，分八组执行 `python -m pytest -q -p no:cacheprovider --tb=short --junitxml=…`。网络组单独设置 `NO_PROXY` 为空格以隔离系统代理。八组退出码均为 0，收集与 JUnit 均为 12,435 项，12,411 通过、24 跳过。新增报告后另跑文档测试。
- 文档检查用 `python -m pytest -q tests/test_petcore_docs.py tests/test_pr_report_discipline.py`，479 项通过。另执行 `ruff check . --exclude artifacts`、`ruff check pet tests petcore examples/petcore-mods` 和 `git diff --cached --check`，均通过。
- 本机原数据目录含两组重名扩展，首次冻结自检报告 `character.shenshen` 与 `tool.ai-browser` 重复。使用临时空白 `APPDATA` 执行 `pwsh -NoProfile -File scripts/build_petcore.ps1 -Clean -Installer -OutputRoot .scratch/webhook245/isolated`，冻结程序 `--check --strict` 通过，38 段 WebP、68 段 WebM、24 张配图、1200 条日句。已比对冻结 Webhook 代码、15 个纪念品文件、14 项扩展清单中的 QQ 和音乐文件摘要。Setup 0.5.0 共 373,257,865 字节，SHA256 `f9a87aa08dd93c053cc6ca38353a56c5b11b9f5ec6fb64f0138dd19248593705`。`Get-AuthenticodeSignature` 检查主程序和安装包均为 `NotSigned`。未执行安装或发布版本。
