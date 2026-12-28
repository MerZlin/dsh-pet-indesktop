# Bongo Cat 1.9.1 全套连袖

## 一、核心特性

接续[九套形象](PR-REPORT-BONGO-NINE-2026-12-19.md)。八套非女仆形象改用女仆的肩肘腕运动和一条完整的袖子轮廓。保留各自的衣料明暗、袖口、腕部纹样和原有按键手势。肩部由领口和发梢遮挡。新版与旧版并存，交付在 `artifacts/bongo-wardrobe-1.9.1/`，未改用户配置和线上目录。

## 二、修改文件说明

主仓 `docs/INDEX.md` +2/−0 登记入口，本报告新增 +41/−0。Mod 仓对照 `.scratch/bongo191/before` 的 1.9.0 工作区，使用 `git diff --no-index --numstat` 统计。以下路径相对 `bongo-feiyu/`，无新增或删除文件。

| 文件 | 增删 | 修改与用途 |
|---|---|---|
| README.md | +2/−2 | 更新本地版本与换装说明。 |
| lite/BUILD.md | +4/−4 | 记录调色、肩部遮挡与九套采样方法。 |
| lite/README.md | +3/−3 | 更新连袖效果和素材入口。 |
| lite/arm_motion.h | +8/−61 | 移除独立分段求解与叠画，加载各套颜色和领口遮罩。 |
| lite/bake_mittens.py | +13/−84 | 移除两段袖子贴图，将星星、宝石等纹样附在腕部。 |
| lite/build.py | +4/−4 | 将颜色写入离线预览并更新双包版本。 |
| lite/check_skin.py | +4/−2 | 拒绝旧分段图层，核对新配色和肩部图层。 |
| lite/drape.h | +8/−8 | 同一曲线使用当前衣料的描边和褶皱颜色。 |
| lite/feiyu.cpp | +2/−2 | 统一两臂的姿势计算入口。 |
| lite/preview.html | +13/−42 | 离线页面同样按整袖绘制和裁切。 |
| lite/seam_test.h | +4/−4 | 对指定服装的袖子、遮罩、手掌采样。 |
| lite/tailor.py | +23/−3 | 按服装生成两端共用的面料颜色表。 |
| lite/test.cpp | +7/−4 | 将接缝回归扩至九套，并按统一手腕角度检查滚轮。 |
| lite/wardrobe.py | +21/−3 | 生成领口遮罩，滚轮按女仆手腕的角度配准。 |
| lite/preview/wardrobe.png | 二进制替换 | 更新双模式原生预览。 |

## 三、性能分析

Windows x64，MinGW UCRT `g++ -O2`，612×354。按 `lite/BUILD.md` 编译运行 `portrait_demo.exe`，Grok、星猫、橙花、礼帽肥鱼和黑猫各两种模式，每组 3000 帧，共 30000 帧。原生 `advance` 加 `paint` 每帧均值在键鼠模式为 807.433–904.436 微秒，双手为 700.339–798.348 微秒，不含窗口提交。上版同五套的对应数据为 920.549–962.262 和 817.771–891.013 微秒。不同时间的短测不能单独证明性能提升。首组工作集 31632 → 31656 KiB，其余九组起止一致。

换装时切换颜色与遮罩。实际重绘时每只手执行一次曲线填充和描边，复用线程局部缓冲。没有新增运行时文件读写、网络、线程、定时器和系统调用。独立版和扩展各切换 29 次，平均 11.89 和 11.82 ms，最大 15.47 和 15.82 ms。第 9、18、27 次私有提交分别为 15320、16236、15408 KiB 和 15196、16316、15300 KiB。未做长期内存测试。

## 四、实机运行记录

- `python -X utf8 lite/check_skin.py <1.9.0 解压目录>` 先报 `each sleeve needs a single outline`。新版两包均通过 `Verified 9 outfits, 6 peripherals and 742 preview layers`。初版星猫滚轮轴向最大偏差 5.30785°，调整滚轮后为 3.37534°，九套最大 4.63885°，沿用原来 5° 上限。
- `python -X utf8 lite/build.py --arms` 每套完成 672 次键鼠伸手、448 次双手伸手和 351 次握鼠采样。八套更改形象的最窄可见采样宽度为 21 像素。女仆两模式 360 帧摘要与 1.9.0 一致。复核 `starcat.png` 和 `comparison.png`，肘部双描边消失，星形纹样保留。
- `portrait_demo.exe` 输出 `1000 native frames, 738 key checks`。Chrome 无头运行预览测试副本，返回 `PASS 550 frames, 742 decoded, alpha=255`。导出 500 帧并排预览。
- `python -X utf8 lite/verify_wardrobe.py dist/BongoFeiyu-Mver-Lite-windows-x64-v1.9.1.zip dist/fun.bongo-feiyu-1.9.1.zip` 实测两包窗口均为 306×177、1224×708、612×354，输出 `Standalone keyboard restart restored GPT winter/purple` 与 `DLC keyboard restart restored GPT winter/purple`。源码包解压重建，两个 ZIP 均 `byte-identical True`。
- Mod 仓 `ruff check bongo-feiyu/lite` 与 `git diff --check -- bongo-feiyu` 通过。桌宠主仓只改报告和索引，运行 `python -m pytest -q tests/test_pr_report_discipline.py`。未跑桌宠全套，运行行为由独立 Mod 原生回归和双包实机覆盖。
