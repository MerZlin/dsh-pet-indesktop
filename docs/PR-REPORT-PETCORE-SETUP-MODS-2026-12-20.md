# Windows Setup 同步已有扩展 · 2026-12-20

[工程日志 L226](PETCORE-LOG.md) · [报告索引](INDEX.md) · [前次测试基线](PR-REPORT-PETCORE-STATE-POOLS-2026-12-20.md)

## 一、核心特性

覆盖安装会检查 14 项随附扩展。首次新增仍需勾选。已有副本即使未勾选也按三段数字版本升级，同版跳过，高版保留。范围包括安装目录、数据根的 `mods`、当前 `dlc_install_dir` 和 DLC 安装记录中的原位置。按标准目录名和 `mod.json` 的 ID、种类验证身份，拒绝损坏清单与链接目标。安装器完成同步后才提供启动选项。

本机发现安装目录内的旅行肥鱼和 Bongo 已为 2.2.0、1.9.4，自定义目录还存在 2.1.0、1.6.0。用户目录也留有旧版 AI 网页。已单独备份这三份旧包和 `dlc-state.json`，再用本次生成的程序升级这三处。未覆盖用户的桌宠主程序。

## 二、修改文件说明

使用 `git diff --numstat`。对原有工作区已修改的安装脚本和构建脚本，按任务开始时快照用 `git diff --no-index --numstat` 单列本次增量。

| 路径 | 增 / 删 | 目的和改动 |
| --- | --- | --- |
| `packaging/petcore.iss` | +102 / −69 | 新装用任务和目录判断，所有扩展另在临时目录提供升级源。移除两项写死的版本和 AI 对话特例，安装后等待同步完成并报告失败位置。 |
| `scripts/build_petcore.ps1` | +12 / −0 | 在构建阶段生成 14 个包的文件摘要，供安装后核对。 |
| `petcore/cli.py` | +4 / −0 | 在启动界面前分流安装器专用命令，避免启动桌宠、写常规配置。 |
| `petcore/mods/setup_sync.py` | 新增 +112 / −0 | 按实际数据根、安装位置与 DLC 记录发现已有包，比较版本，修正对应安装记录，记录失败项。 |
| `petcore/mods/install.py` | +31 / −0 | 复用同盘暂存和替换回滚。核对新文件，保留既有授信、Bongo 配置与额外文件。 |
| `tests/test_petcore_installer.py` | +5 / −11 | 将旧 AI 对话放行例外改为只允许临时暂存，安装目录仍要求勾选和新装判断。 |
| `tests/test_petcore_setup_sync.py` | 新增 +115 / −0 | 验证多处升级、版本比较、配置保留、拒绝错误身份和被改动的暂存文件。 |
| `docs/INDEX.md` | +2 / −0 | 登记安装升级说明。 |
| `docs/PETCORE-LOG.md` | +6 / −0 | 追加 L226 验证记录。 |
| `docs/PETCORE-LOG-INDEX.md` | +1 / −0 | 增加日志索引。 |
| 本报告 | 新增 +48 / −0 | 保留测量、真实安装与本机同步证据。 |

## 三、性能分析

Windows 11、Python 3.12.10。`PYTHONPATH=.` 下运行 `python .scratch/setup-sync/bench.py`。在隔离目录用本次 14 份真实包做测试。耗时统计不含构建和解压，峰值取额外 1 次 `tracemalloc` 采样。

| 场景 | 耗时样本 | 中位数 | Python 峰值分配 |
| --- | ---: | ---: | ---: |
| 没有已安装副本 | 20 | 9.79 ms | 16,976 字节 |
| 全部同版本 | 20 | 19.61 ms | 17,182 字节 |
| 14 项全部升级 | 3 | 854.03 ms | 2,537,732 字节 |

正常桌宠运行时新增轮询、常驻线程和网络请求均为 0。安装阶段启动一个无界面子进程，读取位置、版本和 46,499 字节的摘要文件。Inno 临时写入 452 个文件共 36,240,416 字节，退出回收。升级时为每个旧包在目标盘暂存，复制并核对后才替换。安装期间需要容纳新旧两份和个人文件的副本。无新增在线依赖。本次 Setup 为 369,596,224 字节，比上次增加 29,424 字节。未测进程级长期 RSS。

## 四、实机运行记录

- 实现前 `python -m pytest -q tests/test_petcore_setup_sync.py` 返回 `4 failed`。实现后对安装器、候选打包、DLC 安装、授信、旅行、架构等八个测试文件运行 `pytest -q`，结果 `80 passed in 29.39s`。`ruff check pet/ tests/ petcore/` 和 `git diff --check` 通过。
- `python .scratch/setup-sync/suite.py` 分 12 组执行全部 646 个测试文件，12,229 passed、24 skipped、6 failed。旧版 WebView 打包样本 4 项、旧脚本 BOM 1 项和历史文档品牌检查 1 项与上一版相同。没有进行三轮 CPU 满载复测。
- `scripts/build_petcore.ps1 -Clean -Installer -OutputRoot artifacts/setup-sync` 使用本机开发证书。打包自检 `strict.enabled=true`，`problems=[]`，`Get-AuthenticodeSignature` 返回 `Valid`。安装器 SHA-256 为 `088e1bb932931edb1b7f74846afa4223005726b7b8f7ddd120139ec09e61a092`。
- `python .scratch/setup-sync/compile_qa.py` 和 `python .scratch/setup-sync/qa.py` 用同一份 Inno 扩展任务、文件条目和升级代码，搭配实际冻结程序在隔离目录安装。测试版关闭注册卸载项和创建快捷方式。六轮分别用时 4.85、3.49、4.23、2.58、4.59、3.59 秒，输出 `PASS all six runs`。覆盖首次不选、选两个、未勾选刷新六处、同版及高版、全部 14 项降为旧版后更新、损坏清单保护和错误提示。迁移后的数据根含空格和中文。隔离环境的旅行存档、Bongo 统计和个人配置均保留。
- 在退出桌宠和 Bongo 的情况下备份本机三份旧包及 DLC 状态。用冻结程序 `dsh-pet-core.exe --sync-setup-mods <暂存目录>` 更新后，逐项复核版本和构建摘要。旅行肥鱼 2.1.0 → 2.2.0，Bongo 1.6.0 → 1.9.4，AI 网页 1.0.0 → 2.0.0。Bongo 的 `runtime/config.json` 与 `runtime/ui.json` 字节未变，DLC 无关记录未变。首次含启动 1,068.3 ms，第二次 421.0 ms，第二次包内容及清单修改时间均未改变。用正式 Mod 清单和 `evaluate_item_state` 复核，三者均为 `installed` 且本地版本等于发布版本。
- 备份位于本机 `.scratch/setup-sync/backup-20261220/`，不随产物分发。实测日志在 `artifacts/setup-sync/evidence/`。未覆盖安装用户主程序，也未验证活动进程长期锁定、断电或其他操作系统。同步按单包处理，发生错误时保留未完成项并报告，不回滚其他已成功的包。
