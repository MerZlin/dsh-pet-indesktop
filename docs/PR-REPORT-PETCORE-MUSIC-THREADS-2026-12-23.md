# 音乐识别超时与播放控制并发修复

2026-12-23，基线 `d1f09eed`，分支 `feat/petcore-vpet-architecture`。承接[音乐采样诊断](PR-REPORT-CHAT-DSH-UX-2026-11-01.md)，变更记录见 [L239](PETCORE-LOG.md#l239-音乐识别与播放控制并发修复2026-12-23)。

## 一、核心特性

旧读取线程恢复时保留当前线程的 30 秒降级窗。菜单及设置页共用一条播放控制线程，一次只接收一条命令，忙时明确提示未发送。迟到样本无法放开新采样的占用。

## 二、修改文件说明

相对基线的 `git diff --numstat`，新增报告用 `git diff --no-index --numstat` 统计。无删除文件。

| 文件 | 增删 | 改动与理由 |
|---|---:|---|
| `examples/petcore-mods/media.music/host/now_playing.py` | +11/−8 | 在锁内核对读取线程代际并发布结果，封住退役和超时交界处的竞态。 |
| `examples/petcore-mods/media.music/host/runtime.py` | +129/−66 | 按需创建串行控制线程，隔离超时结果。采样以序号记录占用，防止异步回调误清标志。 |
| `examples/petcore-mods/media.music/host/settings_page.py` | +46/−21 | 设置页使用同一控制线程，Qt 定时器和带序号的信号处理超时与迟到反馈，避免重建页面绕过限制。 |
| `tests/test_petcore_music_smtc_timeout.py` | +30/−0 | 两代读取分别阻塞，先释放旧线程，检查第三次读取和当前线程恢复。 |
| `tests/test_petcore_music_mod.py` | +171/−3 | 通过真实线程和 Qt 按钮覆盖连点、重启、跨入口互斥、超时和乱序采样。 |
| `tests/test_petcore_music_sampling_watchdog.py` | +2/−3 | 使用序号构造在飞采样，移除退役的线程接缝。 |
| `docs/INDEX.md` | +2/−1 | 登记报告，关联音乐诊断。 |
| `docs/PETCORE-LOG.md` | +6/−0 | 记录 L239 验证结果和边界。 |
| `docs/PETCORE-LOG-INDEX.md` | +1/−0 | 登记 L239 供检索。 |
| `docs/PR-REPORT-PETCORE-MUSIC-THREADS-2026-12-23.md` | +77/−0 | 新增本报告，保留实测和复验步骤。 |

## 三、实现要点

- 每条读取线程独有的 `closing` 事件兼作代际标识。取请求、写结果和超时处理均在同一把锁下核对身份。维持原重试上限与当前线程恢复后立即解除降级的行为。
- 控制线程用 `Condition` 等待，执行期间保留唯一槽位。菜单按 1 Hz 轮询检查 3 秒期限，设置页用单次 Qt 定时器。超时只结束反馈等待，底层返回前拒绝后续操作。调用可能已生效，故不重发。停止时不阻塞 GUI 等待同步系统调用。
- 在飞序号与已落地序号分开。超时仍立即提交降级判定，再派发替代采样。若调度失败，工作线程只记失败序号，由 GUI 下一拍核对。取词和控制回调无权释放采样。

## 四、性能分析

Windows 11 10.0.26300，Python 3.12.10，PySide6 6.12.0。本机运行 `.venv/Scripts/python .scratch/music-thread-fix/bench.py`，用 Git 读取基线模块，同进程分别计时。下表用空样本和立即成功的控制接口隔离派发成本，时间为五组每次平均值的中位数，不含播放器延迟和绘制。

| 路径 | 每组次数 | 基线 | 修后 |
|---|---:|---:|---:|
| 常驻线程读取一次，正常每秒一拍 | 2,000 | 16.804 µs | 17.514 µs |
| 每次点击到结果回调，线程已预热 | 300 | 142.142 µs | 23.085 µs |
| 底层阻塞时拒绝重复操作 | 20,000 | 未限流 | 0.343 µs |

本次采样差值 +0.710 µs/拍。控制占用从每次点击创建线程改为首次使用后常驻一条，空闲等待条件变量。设置页每页多一个单次定时器。无新增媒体接口调用、网络和磁盘读写。阻塞再拒绝 100,000 次后仍为 1 条控制线程，`tracemalloc` 回收前后净差 +32 B，不含系统线程栈和 Qt 原生内存。

## 五、实机运行记录

`QT_QPA_PLATFORM=windows` 下运行 `.venv/Scripts/python .scratch/music-thread-fix/probe.py`。使用原生 Qt 事件循环、实际设置页控件和 SMTC，隔离配置只允许随机生成的不存在的播放器名。通过空格键和点击连续触发 10 次，读取状态标签并检查截图，随后经菜单命令和 QtScheduler 确认回调。未向用户播放器发送指令。

```text
sessions 0 failed False degraded False n 51 cold_ms 87.084 warm_median_ms 0.054
reader_exit True
workers 1
busy 播放器仍在处理上一条指令，本次操作未发送。 width 606 height 15
filtered 识别范围内没有可控制的播放器：设置 → 音乐 → 识别范围。 width 606 height 16
Qt result delivered True dirty False
worker_exit True
```

720 像素页宽下两条文字均完整，控件可用，配置未变。按钮、布局、焦点顺序、平台可见性与持久设置契约均未改，未扩测主题及宽度矩阵。探针与截图仅留本机 `.scratch/music-thread-fix/`。

## 六、测试与验证

- 修前定向测试 3 失败。冷却期派发 3 次而预期 2 次，10 次点击没有忙碌反馈，旧回调令新请求从序号 2 提前换成 3。设置页跨入口用例也在接入共享线程前失败。
- PowerShell 下令 `$music = (Get-ChildItem tests/test_petcore_music_*.py).FullName`，设置 `QT_QPA_PLATFORM=offscreen` 和 `PYTHONUTF8=1`。运行 `.venv/Scripts/python -m pytest -q --tb=short $music`，237 passed in 6.25s。
- `.venv/Scripts/python .scratch/music-thread-fix/load.py` 启动 16 个低优先级计算进程，三轮起点 CPU 均为 100%。音乐 mod、采样看门狗、SMTC 超时与运行状态四个测试文件每轮 101 通过，用时 4.10、4.10、4.13 秒。
- `.venv/Scripts/ruff check examples/petcore-mods/media.music $music` 和 `git diff --check` 通过。

## 七、已知限制与后续

首次验证按用户要求限定在音乐 mod，推送前另做全量复核，未打包。Windows 会话数为 0，未验证真实暂停和切歌。系统读取正常，卡死与恢复通过事件控制的阻塞接口复现。Linux 和 macOS 未做真机验证。

## 八、风险与回滚

同步系统调用若永久挂起，控制线程会一直占用一个槽位，重启进程才能恢复控制。采样和歌词线程独立。无新增配置或迁移，回退上述三个实现文件并重启即可恢复基线行为。

## 九、推送前全量复核

Windows 下 `.venv/Scripts/ruff check . --exclude artifacts` 通过。`.scratch/music-thread-fix/full.py` 将 pytest 收集的 650 个文件分成五组。首轮一组在 `test_petcore_net.py` 的模拟 HTTP 503 用例触发系统代理换路，另一组在 `test_webm_reader_lifecycle.py:436` 处理 Qt 事件时发生访问冲突。分别用 `recheck.py` 和 `webm.py` 重跑这两组的全部文件，仅网络测试文件的子进程设置 `NO_PROXY` 为一个空格以隔离 Windows 代理，WebM 读取生命周期文件独立运行，未改系统设置。两组复跑各覆盖 2,739 和 1,994 项。用 `verify.py` 将通过的各组 JUnit XML 与本轮 pytest 收集清单逐项比对，12,332 通过、24 跳过，缺失 0、多出 0。
