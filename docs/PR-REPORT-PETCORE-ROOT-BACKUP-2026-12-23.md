# PetCore 搬迁后保留旧目录（2026-12-23）

## 一、核心特性

基线为 `bdfccf66`。选择「稍后」后，当前进程仍向旧目录写入。下次启动切换到复制时的快照，保留旧目录中后续新增的文件和修改。搬迁不再自动删除旧数据或旧缓存。引导指针最后提交，登记备份位置失败时继续使用原有位置。

本报告更新[原搬迁流程](PR-REPORT-STORAGE-THANKS-PACKS-2026-11-01.md)和[上轮取消与提交边界](PR-REPORT-PETCORE-ASYNC-OWNERSHIP-2026-12-23.md)。现行规则见[规格 §30](PETCORE-SPEC.md)和 [L242](PETCORE-LOG-INDEX.md)。

## 二、修改文件说明

按 `git diff --numstat` 统计，新增报告单独计行。无文件删除。

| 文件 | 增 / 删 | 改动与原因 |
|---|---|---|
| `petcore/storage/roots.py` | 40 / 79 | 去掉按日志删树和重写指针的逻辑。保留兼容入口，旧日志只撤销待删记录。新日志记录备份位置，两个 JSON 文件共用同目录原子替换和失败清理。 |
| `petcore/ui/app.py` | 2 / 8 | 启动取得实例锁后只检查旧版记录，移除后台递归删除线程。 |
| `petcore/ui/settings/roots_job.py` | 12 / 7 | 校验和取消裁决后先写备份记录，再替换引导指针。指针写入失败时撤销本次记录，避免向用户报错后又切换到新根。 |
| `petcore/ui/settings/pages_core.py` | 9 / 6 | 确认、结果和重启提示说明旧目录保留与延迟写入的去向，两个路径按纯文本显示。 |
| `petcore/paths.py` | 1 / 1 | 更正引导位置注释，常规安装下固定指针可能位于搬迁源。 |
| `tests/test_petcore_roots.py` | 130 / 28 | 替换旧的强制删树断言，增加等长修改、新文件、数据与缓存根、历史日志、写入故障及真实 Qt 弹窗回归。 |
| `petcore/AGENTS.md` | 5 / 5 | 更正旧目录处理规则和提交顺序，避免后续按已废止的清理要求开发。 |
| `docs/PETCORE-SPEC.md` | 5 / 4 | 明确备份、失败恢复及固定指针的规则。 |
| `docs/PETCORE-ARCHITECTURE-MAP.md` | 1 / 1 | 更正存储层的搬迁职责。 |
| `docs/PETCORE-ARCHITECTURE-MAP.html` | 1 / 1 | 更新启动流程视图，去掉删除线程的描述。 |
| `docs/INDEX.md` | 2 / 1 | 登记报告，标明原自动删除规则已废止。 |
| `docs/PETCORE-LOG.md` | 7 / 0 | 在 L242 留存改动、验证和未覆盖边界。 |
| `docs/PETCORE-LOG-INDEX.md` | 1 / 0 | 登记 L242 及检索词。 |
| `docs/PR-REPORT-PETCORE-ROOT-BACKUP-2026-12-23.md` | 82 / 0 | 新增本报告，说明复现、性能与回滚。 |

## 三、实现要点

- 继续使用原来的复制、文件数和字节数校验以及取消互斥。校验不能发现等长修改，也无法覆盖复制后的写入。无论两份数据看起来是否相同，搬迁都保留原目录。
- `root-move.json` 新记录使用 schema 2 和 `backup_root`。旧版本只认 `old_root`，即使回退到旧程序也不会依据新记录删除备份。遇到历史待删记录时只移除当前根的记录文件，绝不解析其中的源路径执行文件操作。旧接口 `cleanup_moved_source` 返回 False。
- `location.json` 格式仍为 schema 1。先在目标写入备份位置，再在固定引导位置原子替换指针。指针替换失败时尝试清除本次备份记录。已复制的目标内容仍保留，便于核对。无论该记录是否残留，都不能驱动切换或删除。
- 常规安装的引导指针位于默认数据目录。搬迁后请保留该目录和其中的 `location.json`，否则可能回到默认根。绿色版沿用可执行文件旁的固定引导位置。

## 四、性能分析

Windows 11 10.0.26300，16 个逻辑处理器，Python 3.12.10，PySide6 6.12.0。运行 `$env:QT_QPA_PLATFORM='windows'` 后执行 `.venv/Scripts/python .scratch/roots-backup/probe.py`，用 perf_counter 计时。探针与全仓回归并行，数值只描述本机本轮样本。

| 路径 | 样本 | 中位数 | 最大值 |
|---|---:|---:|---:|
| 真实工作线程复制 1 MiB、校验、写记录与指针、等待退出并接收信号 | 20 个独立目标 | 8.337 ms | 9.229 ms |
| 启动检查，无记录 | 1,000 次 | 0.024 ms | 0.151 ms |
| 启动检查，保留新版备份记录 | 1,000 次 | 0.125 ms | 0.449 ms |
| 启动撤销旧记录，计时不含样本准备 | 100 次 | 0.491 ms | 0.907 ms |

每次 GUI 启动取得锁后检查一次本地记录。无新增轮询、网络或常驻线程，省去原有的清理线程和整树扫描。每次成功搬迁仍使用一个工作线程、两份 JSON 临时写入和两次原子替换。失败时额外尝试移除自己的临时文件或记录。复制缓冲仍为 1 MiB，未增加按目录大小常驻的内存结构，未测进程内存峰值。磁盘会长期保留源文件，复制 1 MiB 样本后源和目标分别占用 1 MiB 文件内容，另有少量元数据。

## 五、实机运行记录

使用本机临时目录和真实 Qt 事件循环，子进程的应用数据和用户目录环境变量均指向测试目录。先运行真实搬迁任务，将源文件从 `before` 改为同样六字节的 `edited`，再新增文件。分别以新版记录、旧版待删记录和已撤销旧记录启动三次独立的 PetCore GUI 进程。每次都通过 CLI 解析位置，在进入 Qt 事件循环后退出，核对备份、指针字节和新根快照。另用同名目录阻止文件原子替换，验证真实文件系统拒绝写日志时的行为。

```text
fresh record 2 old_root key False
new boot 0 root new-root journal True platform windows
backup ok, pointer unchanged, snapshot ok
legacy boot 0 root new-root journal False platform windows
backup ok, pointer unchanged, snapshot ok
repeat boot 0 root new-root journal False platform windows
backup ok, pointer unchanged, snapshot ok
journal failure: failed True unchanged True temps 0
```

`python .scratch/roots-backup/check.py` 在隔离环境执行 `python -m petcore --check --out <临时文件>`，得到 `check 0 data_root True cache_root True source retained True`。

`python .scratch/roots-backup/qt.py` 与 `python .scratch/roots-backup/light.py` 在 Windows Qt 插件上以临时设置宿主构建实际常规页和搬迁弹窗，覆盖 720、820、1120 宽度、明暗主题和 1.3 倍字体。默认按钮为「稍后」，Esc 或点击「稍后」均未重启，失败时恢复更改目录按钮。核看控件截图，长中英文路径换行后新旧位置和说明完整，两个按钮可见。默认弹窗 511 × 179，长路径大字 667 × 298，单位为 Qt 逻辑像素。原图与探针保存在本机 `.scratch/roots-backup/`，不入库。没有新增设置、控件、快捷键、布局或动画，无新增平台可见性条件。

## 六、测试与验证

- 改动前，备份保留、旧日志、提交顺序、临时文件和重启提示合计 8 项先失败。修复后 `python -m pytest -q tests/test_petcore_roots.py tests/test_petcore_settings_assets_links.py tests/test_petcore_architecture.py` 共 75 通过。
- 另跑 CLI、设置、托盘、迁移、迁移安全、配置重载和作用域 7 个文件，104 通过。`python .scratch/roots-backup/load.py` 启动 16 个低优先级计算进程，三轮起点 CPU 都为 100%，每轮目录测试 42 通过，分别用时 2.11、2.43、7.75 秒。
- `python .scratch/roots-backup/full.py` 通过 pytest 收集 650 个文件，分 8 组独立执行 `python -m pytest -q -p no:cacheprovider --tb=short`。Qt 使用 offscreen。WebM 生命周期与低优先级预热分组隔离，仅网络测试 test_petcore_net.py 子进程将 NO_PROXY 设为单个空格，避免受 Windows 代理影响，系统配置不变。`python .scratch/roots-backup/verify.py` 逐项核对收集清单和各组 JUnit XML，共 12,403 项，12,379 通过、24 跳过，失败 0、遗漏 0、多出 0。
- `.venv/Scripts/ruff check . --exclude artifacts` 与 `git diff --check` 通过。

## 七、已知限制与后续

本轮保留备份，未做写入冻结、增量合并、内容级校验或断电恢复。复制之后的更改不会自动同步至目标。旧根中的新增和修改可从备份找回。仅验证 Windows，未做 macOS、Linux、跨物理磁盘、断电或打包验收。

## 八、风险与回滚

两次原子替换不构成跨文件系统事务。指针提交前中断，仍按原指针启动。新记录本身无法触发删树。回滚前应保留两份数据与固定引导指针，检查是否还有未撤销的旧版待删记录。不要让带有旧自动删除逻辑的版本读取这些历史记录。
