# Bongo Cat 五套形象与握鼠动作

2026-12-18，Windows x64 本地构建 1.7.0。Mod 仓 main 基线 `068ec28`，桌宠主仓基线 `bfdd098f` 加已有工作区变更。承接[1.6.0 验证记录](PR-REPORT-PETCORE-FEIYU-DLC-2026-12-18.md)。未修改线上下载索引，未覆盖已安装版本。

## 一、核心特性

右键打开「设置...」即可选择肥鱼女仆、肥鱼鲸鱼毛衣、GPT 白龙、GPT 贝雷帽冬装或 Grok 黑金礼服。键盘、鼠标和鼠标垫按角色切换。GPT 默认白眼流口水，勾选「GPT 紫色大眼」后，两套服装共享选择，Alt+0 回到选定表情。沿用两种操作模式、呼吸、眨眼和四组动态表情。

五套形象独立于桌宠。独立版和 PetCore 扩展各自立即保存到运行目录的 `ui.json`，原有按键统计、缩放和快捷键继续生效。缺少或无法识别的形象回退到肥鱼女仆。图 6 的两块固定大臂已从原装头身合成中移除，保留领口、围裙和后方头发。

## 二、修改文件说明

来自 `git diff --numstat` 和 `git ls-files -o --exclude-standard`。新增文本按行计，PNG 按二进制计。下表路径相对 Mod 仓 `bongo-feiyu/`。没有删除文件。

| 文件 | 增删 | 用途 |
|---|---|---|
| README.md | +4/−0 | 给出本地构建入口，保留旧版发布链接。 |
| lite/README.md | +12/−5 | 说明五套形象、待机表情、旧配置回退及构建来源。 |
| lite/assets/config.json | +129/−129 | 默认姿势在鼠标垫右侧和下沿留出旋转空间。 |
| lite/assets/config_standard.json | +129/−129 | 从其他模式切回键鼠后仍用同一组落点。 |
| lite/assets/config_keyboard.json | +129/−129 | 双手预设内共存的键鼠参数同步，防止切换时错位。 |
| lite/assets/img/motion/body.png | 二进制更新 | 从原始半身底稿重烘，跳过固定大臂。 |
| lite/assets/img/standard/sleeves.png | 二进制更新 | 按新落点重烘原装握鼠手。 |
| lite/bake_mittens.py | +25/−1 | 共用掌心和袖口形状，增加针织纹、绳结、毛边和金红装饰。 |
| lite/build.py | +37/−8 | 同批裁边素材用于 EXE 和离线预览，构建两个 1.7.0 ZIP。 |
| lite/check_skin.py | +20/−0 | 检查原装固定肩、落点唯一性、预设一致性和包内预览图层。 |
| lite/feiyu.cpp | +152/−67 | 切换和保存外观，加载当前角色的图层，按姿势选择鼠标和按键高亮。 |
| lite/test.cpp | +125/−1 | 从合成像素复查滚轮角度、三键高亮、换装和动态表情复位，输出计时和预览帧。 |
| lite/portraits/feiyu_winter.png | 新增 PNG | 生成毛衣、针织帽和鲸鱼图案的透明底稿。 |
| lite/portraits/gpt.png | 新增 PNG | 白龙原装，眼口留给动画图层。 |
| lite/portraits/gpt_winter.png | 新增 PNG | GPT 冬装，保留龙角、绳结和围巾。 |
| lite/portraits/grok.png | 新增 PNG | 以用户图 3 的金发、王冠与蝠翼为造型依据。 |
| lite/wardrobe.py | 新增 +397 | 为新底稿定位五官、袖子及三组主题外设，构建时生成逐姿势资源。 |
| lite/wardrobe_preview.py | 新增 +40 | 从原生测试 BGRA 帧生成双模式、表情、四角对照图。 |
| lite/preview/wardrobe.png | 新增 PNG | 展示两种操作模式下的五套服装及两种 GPT 待机表情。 |
| lite/preview.html | 新增 +96 | 离线切换形象、桌面、表情和输入，按需解码图层。 |
| lite/verify_wardrobe.py | 新增 +167 | 在独立临时目录启动两个发行包，驱动真实 Win32 控件，检查重启和计数。 |

主仓仅新增本报告（+58/−0）并在 `docs/INDEX.md` 新增登记（+2/−0）。已有主仓业务改动及早前索引行均未计入。

## 三、性能分析

Windows 11 x64，Python 3.12.10，MinGW-w64 UCRT g++，612×354。以下命令从 `E:/Work/dsh-pet-mod/bongo-feiyu` 执行。用含 psutil 的 Python 环境执行实机探针。

- `python -X utf8 lite/build.py` 的原生回归中，原装键鼠、双手键盘各推进和合成 3000 帧，平均每帧 134.515、148.820 微秒。工作集分别从 49416 到 49436 KiB、50284 到 50284 KiB。该进程已遍历五套图层，计时不含 Windows 窗口提交。
- `python lite/measure.py <解压目录>` 启动 1.6.0、1.7.0 各两种模式，分别在 5、10、15 秒取样。15 秒时键鼠工作集从 28.46 增至 30.35 MiB，私有提交从 13.73 增至 14.16 MiB。双手工作集从 27.85 增至 28.35 MiB，私有提交从 13.72 增至 14.15 MiB。测试时桌面输入未隔离，这些是短时观察。
- `python -X utf8 lite/verify_wardrobe.py dist/BongoFeiyu-Mver-Lite-windows-x64-v1.7.0.zip dist/fun.bongo-feiyu-1.7.0.zip` 在独立版和扩展各切换 17 次。同步处理含载入、刷新、保存，独立版均值 13.03 ms、最大 23.98 ms，扩展均值 12.94 ms、最大 17.09 ms。第 5、10、15 次独立版私有提交依次为 15164、15992、15512 KiB，扩展为 15972、15500、15116 KiB。
- 角色或眼型变化时重新读取本地配置、查找内嵌资源、生成 33 个身体位移缓存、写一次偏好。替换时新旧缓存短暂共存。鼠标旋转在构建时完成。新形象待机时多一次眼口图层合成，沿用已有计时器，稳态没有新增系统调用、网络、文件读写或工作线程。独立包从 7810789 增至 26606806 字节，扩展从 7828940 增至 26615430 字节，含离线可交互预览。

## 四、实机运行记录

1. 原版先运行原生回归，输出 `wheel: lost=0 max angle error=38.2645`、`fixed shoulder removed=0`、`all outfits=0`。角度取肩到掌心方向与掌心到滚轮色块中心方向的绝对夹角。侧键颜色与滚轮分开后，从最终画面测量五套共 585 个姿势，肥鱼两套最大 0.569183°，GPT 两套 0.664795°，Grok 0.639377°。全部可定位，三种按键分别点亮且滚轮中心保留，输出 `fixed shoulder removed=1`、`all outfits=1`。

   用滚轮色块的二阶中心矩估算椭圆长轴相对手臂的夹角。旧版固定滚轮的平均绝对偏差 13.34°，最大 34.99°。首次旋转后轮廓描边使 GPT 最大偏差达到 7.54°，新增断言返回 8。用同心填充替换描边，肥鱼平均 0.94°、最大 3.30°，GPT 平均 1.20°、最大 3.75°，Grok 平均 1.01°、最大 3.27°。测量使用原尺寸像素，包含栅格化误差。

2. 构建生成的两份 ZIP 通过 CRC 和隔离安装。在临时索引中替换本地文件的版本、文件名、大小和摘要，调用主仓 `install_dlc_item`，得到两次 `True 已安装` 和 `EXEs match`。实际运行独立 EXE 及扩展的 `BongoFeiyuRuntime.configure`，通过原生菜单命令打开设置，实测尺寸为 306×177、1224×708、612×354。输出 `Standalone keyboard restart restored GPT winter/purple` 和 `DLC keyboard restart restored GPT winter/purple`，保留旧日记录。未通过在线商店发布或更新。
3. `python -X utf8 lite/check_skin.py <独立包解压目录>` 输出 `Verified 5 outfits, 3 peripherals and 2753 preview layers`。Chrome 无头加载离线页面，在测试副本里切换服装、模式、表情与落点，得到 `PASS: 250 frames, 150 decoded; alpha=254`。查看原生渲染对照图、真实设置窗口和离线页面，确认袖子、发饰和桌面对应角色，右下角鼠标与键盘分开。原生表情图和对照图由 `lite/test.cpp` 与 `lite/wardrobe_preview.py` 生成。用两种模式分别渲染 5 套形象共 480 帧，得到 240 帧并排动作预览，并逐套遍历 52 和 30 个落点，输出 `410 key checks passed`。
4. Mod 仓修改的 Python 文件通过 ruff，`git diff --check` 通过。桌宠主仓 `QT_QPA_PLATFORM=offscreen`，先执行 `python -m pytest -q tests/test_pr_report_discipline.py tests/test_petcore_dlc_installers.py`，435 passed。加入本报告后复跑 437 passed。全量 `python -m pytest -q` 输出 `7 failed, 12176 passed, 24 skipped, 18 warnings in 1579.31s`。从 `git archive bfdd098f` 单独导出相关源码、测试与文档，复跑 `test_bundle_slim.py` 与另外三个失败用例，输出 `7 failed, 13 passed`。四个瘦身用例的样例缺少 Qt WebView 库，另外三项为历史文档命名检查、旧打包脚本 BOM、HTTP 503 重试行为。七项均能在未含本次改动的基线上复现。
