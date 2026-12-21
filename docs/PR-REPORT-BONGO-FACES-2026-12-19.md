# Bongo Cat 1.7.0 原画五官与眨眼

## 一、核心特性

接续[五套形象与握鼠动作](PR-REPORT-BONGO-WARDROBE-2026-12-18.md)。基础女仆仍用原来的整张头身和局部覆盖。新形象保留各自的底稿和独立表情层，从用户正面参考图裁出眼口，按原生分辨率配准。冬装肥鱼用底稿的发际轮廓裁去越界像素，去掉眼眉和嘴周的浅色底。紫眼用补发的白龙正面图。白眼参考图缺左侧外眼角，镜像完整眼睛补齐。半闭保留眼白，闭合时仅保留从原图上眼线提取的细睫毛。两套龙共用眼型。用户目录中的设置与计数、线上版本和商店索引均未修改。

## 二、修改文件说明

Mod 仓 `bongo-feiyu/lite/` 已有本地改动。以下增量用 `git diff --no-index --numstat` 对照本轮开始时的副本计算。没有删除文件。

| 文件 | 增删 | 用途 |
|---|---|---|
| wardrobe.py | +55/−90 | 构建时读取 152×80 原画帧，四组快捷表情复用眼口，保留星光、火花和睡眠符号。 |
| check_skin.py | +38/−0 | 从离线包解码图层，检查原画一致性、眨眼范围、白眼睫毛以及冬装残边。 |
| portraits/faces/feiyu_winter.png | 新增 PNG | 毛衣参考图的蓝眼与淡嘴，保留刘海边缘。 |
| portraits/faces/gpt.png | 新增 PNG | 白眼和双道口水，使用单独的闭合帧。 |
| portraits/faces/gpt_purple.png | 新增 PNG | 淡紫瞳孔、高光和小嘴，替换早期调色试样。 |
| portraits/faces/grok.png | 新增 PNG | 蓝眼、外睫毛和带尖牙的笑嘴。 |
| portraits/faces/gestures.png | 新增 PNG | 从基础表情分离的笑眼、挤眼、闭眼及三种嘴型。 |
| preview/wardrobe.png | 二进制替换 | 刷新双模式七行原生合成图。 |

主仓 `docs/INDEX.md` +2/−0 登记报告，本报告新增 +35/−0。试用包位于 `artifacts/bongo-wardrobe-1.7.0/`，未纳入源代码。

## 三、性能分析

Windows x64，Python 3.12.10，MinGW-w64 UCRT，612×354。Mod 目录 `python -X utf8 lite/build.py` 编译原生回归。另在 `.cache/lite` 使用 `blink.exe` 调用真实 `Model.advance` 和 `paint`，四种新服装含两种龙眼共六种状态，两种模式各跑 3000 帧，合计 36000 帧。键鼠各组均值 186.606–209.272 微秒/帧，双手 202.154–250.758 微秒/帧，不含窗口提交。首组工作集 23572 → 23624 KiB，其余 11 组起止值相同。原装回归两模式各 3000 帧均值 127.364 和 138.621 微秒。

新 PNG 只在构建时读取。运行时仍按 8.4 秒三个眨眼、每次 175 毫秒切换已有图层，未增加系统调用、文件读写、网络、线程或定时器。两个 ZIP 各增加 509539 字节。两包各切换 17 次，独立版平均 13.27 ms、最高 17.46 ms，扩展平均 13.09 ms、最高 17.34 ms。第 5、10、15 次私有提交分别为 15924、15616、15212 KiB 和 15028、15116、15996 KiB，短时测量不能推断长期趋势。

## 四、实机运行记录

- `python -X utf8 lite/check_skin.py <解压目录>` 在旧版、紫眼试样和白眼叠睫毛试样分别触发 `AssertionError: feiyu_winter`、`AssertionError: gpt_purple`、`overlapping dragon eyelids`。新版输出 `Verified 5 outfits, 3 peripherals and 2753 preview layers`，预览与 EXE 共用构建图层。
- `python -X utf8 lite/verify_wardrobe.py dist/BongoFeiyu-Mver-Lite-windows-x64-v1.7.0.zip dist/fun.bongo-feiyu-1.7.0.zip` 通过 CRC、Win32 控件切换和重启。输出 `Standalone keyboard restart restored GPT winter/purple` 和 `DLC keyboard restart restored GPT winter/purple`。
- `blink.exe` 在 0、1700、1750、1820、1900 毫秒取样，固定呼吸位移，12 组均通过眼区外像素不变与首尾整帧相等断言。查看 `blink.png`，确认白眼收成一条线，冬装嘴周无白框。`preview_motion.exe` 输出 `480 native frames; 410 key checks passed`。`python motion.py` 生成 240 帧双模式预览。
- `ruff check lite/wardrobe.py lite/check_skin.py` 通过。主仓仅新增文档及索引，运行 `python -m pytest -q tests/test_pr_report_discipline.py`，未重跑主仓全套。Mod 仅改贴图和构建时的表情合成，原生运行时、配置、平台分派和包格式未变。
