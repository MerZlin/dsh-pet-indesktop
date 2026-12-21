# 肥鱼 Bongo Cat 1.6.0、DLC 跨盘安装与热加载

2026-12-18，主仓 `feat/petcore-vpet-architecture` 基线 `bfdd098f` 加工作区原有 L220，Mod 仓 `046d283 → 068ec28`。承接[官方资源决策](decisions-official-dlc.md)和[上次自定义目录热加载修复](PR-REPORT-PETCORE-QT-TTS-DLC-2026-12-17.md)。

## 一、核心特性

肥鱼键鼠与双手键盘改用固定轮廓的藏蓝金边花袖，30 ms 内完成拍键。浮窗和设置显示本地当天数据，复用已有日记录，跨午夜沿用按键边沿状态。桌宠将 llama.cpp 和独立 DLC 解包在目标盘，校验入口后再换目录。安装扩展及角色时后台扫描，旧场景继续运行。新扩展可以单独启动，替换已有扩展时仍须解除旧监听并重新导入。

## 二、修改文件说明

以 `git diff --numstat` 为基础，剔除原工作区的 L220 及其徽标代码。主仓没有删除文件。

| 主仓文件 | 增删 | 用途 |
|---|---|---|
| `petcore/dlc/installers.py` | +36/−90 | 共用同盘临时目录，直接提交内层目录，校验失败清理，回滚失败保留备份。 |
| `petcore/ui/app.py` | +108/−26 | 后台收集、拒绝过期结果，在 Qt 线程应用。单次模块遍历，首次安装按需加载，减少重复重建设置页。 |
| `petcore/ui/settings/page_dlc.py` | +70/−4 | 统一安装和 aboutme 成功后等待异步刷新，区分取消和重载，关闭后不写控件。 |
| `petcore/ui/settings/page_mods.py` | +25/−0 | 扩展管理的一键安装也复用后台角色刷新。 |
| `tests/test_petcore_dlc_installers.py` | +27/−0 | 仅在系统换卷边界注入 EXDEV，验证损坏更新后旧版仍在。 |
| `tests/test_petcore_dlc_ui.py` | +66/−0 | 真实事件循环、回调线程与异步安装后切换，断言保留已有扩展管理器。 |
| `docs/PETCORE-LOG.md`、`docs/PETCORE-LOG-INDEX.md`、`docs/INDEX.md` | +6、+1、+2 | 追加 L221 与报告索引。 |
| `docs/PR-REPORT-PETCORE-FEIYU-DLC-2026-12-18.md` | 新增 +56/−0 | 本次验证和交付依据。 |

Mod 仓 `git show --numstat 068ec28` 共 99 文件，+211/−152。根 `README.md` +4/−2 与 `bongo-feiyu/README.md` +4/−2 更新入口。`dlc-index.json` +19/−18 同步双包大小、摘要、独立启动文件与统计保留路径。`bongo-feiyu/THIRD_PARTY_NOTICES.md` +3/−1 标注来源。以下相对 `bongo-feiyu/lite/`。

| 文件 | 增删 | 用途 |
|---|---|---|
| `README.md` | +6/−6 | 解释按天计数和升级备份。 |
| `bake_mittens.py` | 新增 +97 | 根据用户提供的手部参考绘制刚性袖口和短运动线。 |
| `assets/img/standard/{hand/0..51,up,sleeves}.png`、`assets/img/keyboard/{lefthand/{0..14,leftup},righthand/{0..14,rightup}}.png` | 二进制 86 项 | 各键独立落点、抬手和 117 格鼠标图集。 |
| `build.py` | +2/−2 | 设置正式包版本和摘要。 |
| `check_skin.py` | +24/−104 | 检查掌心位置、袖体面积、金边和人物遮挡。 |
| `feiyu.cpp` | +36/−17 | 分手记时，整图位移，按本地日读取统计。 |
| `test.cpp` | +16/−0 | 检查跨日与拍键阶段。 |
| `preview/qa_contact_sheet.png`、`preview/keyboard-taps.png`、`preview/expressions.gif` | 二进制 3 项 | 更新原生渲染效果。 |

## 三、性能分析

Windows 11 x64 26200，Python 3.12.10。`PYTHONPATH=.`，使用 `.venv/Scripts/python -X utf8` 执行 `.scratch/feiyu-dlc/` 下本地探针。计时用 `perf_counter`，在本地已下载 ZIP 上计时，不含网络。样本为单机观察，不能保证任意第三方扩展执行耗时。

| 探针 | 样本 | 输出 |
|---|---|---|
| `probe.py`，官方 25,127,043 B llama.cpp ZIP，C 盘数据和 E 盘目标 | 1 次初装、2 次更新 | 313.8、324.6、315.5 ms，全部找到 `llama-server.exe`。旧版 364 ms 后 WinError 17。 |
| `probe.py`，未挂桌宠窗的 CoreHost，5 ms 定时器 | 前后各 3 次 | 旧版 671–738 ms 无回调，异步版总计 129–136 ms，最大间隔 11–16 ms。 |
| `live.py --baseline` 从 Git 读取旧 app 与 DLC 页，`live.py` 使用当前工作区。真实 PetManager 和设置窗，5 ms PreciseTimer | 基线初装与重装各 1 次，新版各 2 次 | 旧最大间隔 1585.8、1610.2 ms。新版初装 195.9、284.0 ms，重装 243.3、198.4 ms。全流程 1104.7–1778.5 ms，初装沿用原管理器。 |
| Mod 仓 `python -X utf8 lite/build.py --demo` | 每模式 3000 帧 | 键鼠工作集 25252 → 25296 KiB，双手 27028 → 27028 KiB。 |

桌宠不加常驻计时器和网络请求。安装后每次提交一次收集任务，复用更新线程池，首次使用可能创建一个线程。发布前旧目录对象与新快照短时共存，未测主程序峰值。解包在目标盘，无内层目录整树复制。肥鱼沿用原输入轮询和保存周期，每次轮询多一次本地日期查询，日记录上限 180 行，无额外逐键磁盘写入。设置页重建、运行时启停和 Qt 绘制仍在主线程。

## 四、实机运行记录

- `pytest -q tests/test_petcore_dlc_installers.py -k cross_volume` 改前 `[Errno 18] WinError 17`。真实官方 ZIP 改前复现 Windows 17，改后连续三次成功。未修改用户数据目录，未启动模型推理。
- `pytest -q tests/test_petcore_dlc_ui.py -k async_reload` 改前缺少异步入口。相关四组测试 38 passed。PowerShell 枚举 `tests/test_petcore_*.py` 后 `python -X utf8 -m pytest -q --tb=short` 得 3568 passed，4 skipped，311.21 s。`ruff check petcore tests pet` 通过。
- `python -X utf8 -m pytest -q --tb=short` 全仓进程异常退出，无完整结果。单独跑旧版瘦身、文案、镜像和打包组 160 passed，6 failed。四项瘦身样例缺 Qt WebView 文件，一项文案命中历史文档，一项旧版 `build_onedir.ps1` 缺 BOM。实物包的 Qt6WebView.dll 与 qtwebview_webview2.dll 分别为 60216、132408 B。
- [肥鱼正式版](https://github.com/MerZlin/dsh-pet-mod/releases/tag/bongo-feiyu-v1.6.0) 与 `packs-v1/dlc-index.json` 已更新，保留旧标签。通过 `gh release download` 回下载，`check_release.py .scratch/feiyu-dlc/remote` 核验 SHA-256、大小、其余条目未变、两包可由真实安装器安装、程序一致，输出 `Win32 FeiyuMver visible 1`、`Win32 FeiyuMver visible 2`、`stopped`。原生预览检查了键鼠 / 双手抬手和落键，跨日测试使用确定日期，没有修改系统时间。
- 隔离 APPDATA 运行 `./scripts/build_petcore.ps1 -Installer -OutputRoot dist-unsigned-2026-12-18-feiyu`，`--check --strict` 无诊断，`Successful compile (115.265 sec)`。安装包 356152573 B，SHA-256 `de0e4efae4477356aaf6f6905c01f76c372fd22976a39e38413941a6290b493f`，NotSigned。未覆盖本机现有安装，未验证其他平台。
