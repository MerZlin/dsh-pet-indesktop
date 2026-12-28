# 在设置中导入旧版桌宠配置

基线 `49aaa45e`，分支 `feat/petcore-vpet-architecture`。关联 [L228](PETCORE-LOG.md)、[设置变更门禁](SETTINGS-CHANGE-GATES.md)、[启动迁移](PETCORE-ARCHITECTURE.md) 和[上一批记忆召回](PR-REPORT-PETCORE-MEMORY-RECALL-2026-12-21.md)。

## 一、核心特性

打开「设置 → 常规 → 数据 → 导入旧配置」，选择旧版 `config.json` 或 `config-slot-N.json`、`config-pet-N.json`。预览显示全局、本宠、相同和跳过的项数。「查看项目」列出变更名和重启标记。确认默认为取消，按 Esc 留在设置页。「导入并保存」同时保存本窗口修改，导入值覆盖同名修改，刷新后关闭设置。

## 二、修改文件说明

| 文件 | 增删 | 原因 |
|---|---:|---|
| `petcore/settings_import.py`（新增） | +138/−0 | 复用元数据、旧名和当前校验，按文件合并、备份，在写入失败时恢复。 |
| `petcore/ui/settings/pages_core.py` | +12/−0 | 常规页数据卡增加搜索入口，搬迁数据时禁用按钮。 |
| `petcore/ui/settings/dialog.py` | +99/−16 | 连接文件选择、预览和确认，复用重置后的同步与关闭步骤，避免旧控件回写。 |
| `petcore/ui/settings/style.py` | +13/−0 | 使说明、详情与焦点边框在两种配色下都可见，样式限于导入相关控件。 |
| `tests/test_petcore_settings_import.py`（新增） | +268/−0 | 检查真实文件和 Qt 事件，覆盖旧名、分档、单位、异常值、取消、并发修改与写入回滚。 |
| `docs/PETCORE-LOG.md` | +7/−0 | 记录 L228 的行为和验证边界。 |
| `docs/PETCORE-LOG-INDEX.md` | +1/−0 | 登记 L228。 |
| `docs/INDEX.md` | +1/−0 | 增加导入与恢复的排查入口。 |
| 本报告（新增） | +61/−0 | 保存实测数据和累计门禁。 |

以上按 `git diff --cached --numstat` 统计，无删除文件。

## 三、实现要点

- 此操作是一次性命令，没有新增持久键。默认定位已存在的旧数据目录。读取 UTF-8 或带 BOM 的 JSON，选择 `config.json` 时同时检查同目录的 `config-slot-0.json`。单宠档案只能提供本宠偏好。
- 依据 `SETTINGS` 和旧迁移表识别共同项，同一来源中新名优先。旧壳含 `voice_chime_pitch` 且无 `schema` 时，将报时语速偏移和音量百分比换成倍率。现版归一化后仍不合法的值被跳过。直播模式与色键一起应用，避免相互覆盖。
- 不导入角色、位置、成员、会话、记忆内容、账户、扩展私有字段、授权和执行程序路径。保留本机独有配置。沿用旧版密钥样式筛查，预览和日志均不打印配置值。
- 仅在确认后用现有目录锁读回最新目标，合并本窗口修改和已确认的差异。每份涉及的原文件先备份，再调用 `Config.save` 逐文件原子替换。第二份失败时还原第一份和内存。启动七域迁移流程与标记保持不变。

## 四、性能分析

Windows 11 26200、Ryzen 7 H 255、Python 3.12.10、PySide6 6.12。`python ../importbench.py` 在临时目录使用 `DEFAULTS` 加 3 个键构造两份文件，共 301 个输入键、8940 字节，交替导入和还原 4 个差异。预热 3 次，`perf_counter_ns` 计时，另用 `tracemalloc` 测单次峰值。

| 操作 | 样本 | 中位 ms | P95 ms | 峰值 KiB |
|---|---:|---:|---:|---:|
| 选文件后预览 | 200 | 1.023 | 1.497 | 77.5 |
| 确认后备份并保存主宠文件 | 50 | 3.662 | 5.261 | 131.1 |

常规页多一行和一个按钮，空闲新增轮询、定时器、网络和常驻线程均为 0。每次选文件读取 1 至 2 份 JSON，200 次预览后写锁和备份目录仍为 0。确认时新增锁文件访问、备份目录、复制和读回，沿用临时文件替换，样本每次保留 9635 字节原件。无新增数据缓存，临时内存随操作释放，磁盘备份随确认次数增长。

## 五、实机运行记录

- 只读本机两个旧版目录，写入隔离的临时配置。预览输出 `files 2 changes 16 shared 10 unchanged 59 skipped 71` 和 `files 2 changes 24 shared 10 unchanged 51 skipped 77`。两组实际导入后均 `reload ok, repeat 0 backup equal, sources unchanged`，复查新版本独有偏好和活跃宠物均保留，源文件逐字节未变。
- `QT_QPA_PLATFORM=windows python ../ui.py`。临时数据根、真实 `CoreHost` 与 Qt 文件选择器。125% 缩放下检查 720×500 和 1100×760、浅深色、13 和 18 号字。搜索跳转正确，按钮 88×28 全部可见。窄窗页面仍可横向滚动 46 像素。确认框第一次抓图暴露浅色文字对比不足，改用设置页配色后复查正文、展开项目和键盘焦点。
- 实际预览“全局 1 项、本宠 2 项。已相同 0 项，跳过 2 项”。Esc 后 `cancelled True 3`。确认后 `accepted 1 memory 6 scale 1.28 volume 0.44 backup 1 active [0]`。`python -m petcore --check --root ../core-check` 退出 0，`problems` 为空。临时脚本和截图在工作区 `.scratch/recall/`，未随程序分发。
- `python ../combined.py` 串联两个功能。合成私聊与 QQ 各自声明不同的姓名，导入旧配置将记忆注入条数调为 1，再重建配置与记忆服务。输出 `settings imported 3 memory files untouched 5 restart K=1, visible name 5 of 5 QQ leaks 0`。重新导入备份后，配置快照与初始值一致。

## 六、测试与验证

先用缺失的导入接口和界面复现失败，再加入关联开关、异常数字、文字对比、外部修改、实际文件选择器及旧报时单位的失败用例。`python -m pytest -q tests/test_petcore_settings_import.py` 最终 16 passed，合并设置、架构与文档检查 520 passed。用 31 组不同类型的值各试 298 个键，预览均未写盘。`QT_QPA_PLATFORM=offscreen python ../real_extra.py` 另验快捷对话到本机 Gemma 的三次新会话，虚构的饮料、上课时间、姓名均命中，耗时 7.5、4.0、5.1 秒。

在干净基线 `bfdd098f` 按测试名复现 7 项旧失败。打包 `test_bundle_slim.py` 4 项缺 WebView 样本，另有历史文档品牌检查、Windows 脚本 BOM、HTTP 503 重试各 1 项。按用户指定的例外逐一比较失败名与断言，未更改这七项及相关测试。

- `python -m ruff check pet tests scripts petcore examples/petcore-mods/ai.chat` 通过。`QT_QPA_PLATFORM=offscreen python -m pytest -q --tb=short` 最终 `7 failed, 12182 passed, 24 skipped, 20 warnings in 1466.88s`。前一轮也只有同样 7 项失败。初版提前标记旧回复导致 `test_mark_replies_uses_session_texts` 失败，已修正并验证外部记忆 16 项通过。核对两项功能共 8 个实现和测试文件，与最后一次全仓运行时的版本一致。
- `python ../stress.py` 在 16 个逻辑核心持续负载下复跑 `tests/test_petcore_` 前缀的 interop_memory、ai_memory、memory_service、memory_view、external_memory、quick_chat、settings_import、settings_reset、settings_close、settings_search。每轮均 121 passed，分别 80.23、93.52、75.04 秒。`psutil.cpu_percent` 分别采样 55、62、53 次，三轮均值均为 100.0%。

## 七、限制与回滚

仅处理可识别的配置，不执行旧版程序或导入整套用户数据。macOS、Linux 和系统原生文件框未实机操作，自动验证使用 Windows 上 Qt 提供的文件选择器。双文件写入没有跨文件断电事务。需要恢复时退出桌宠，用数据目录中对应 `config-import-backup-*` 内的原件还原同名文件，重新启动。代码可单独回退本提交。
