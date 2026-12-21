# Bongo Cat 1.9.4 头身与肩部配准

## 一、核心特性

承接[1.9.3 前景遮挡](PR-REPORT-BONGO-FOREGROUND-2026-12-19.md)。九套服装的头身等比放大约 11.2%，发顶至下巴的设计高度从 196 增至 218 像素。画布宽度仍为 612，高度从 354 增至 378，键鼠保留原尺寸。肩关节距中线从 55 增至 61 像素，保持大臂 40%、小臂 60%。触键时根据新的肩部位置重新计算姿势。产物在 `artifacts/bongo-wardrobe-1.9.4/`，保留旧版及用户配置。

## 二、修改文件说明

主仓 `docs/INDEX.md` +2/−0，登记入口。本报告新增 +46/−0。Mod 仓对照 `.scratch/bongo194/before` 的 1.9.3 工作区使用 `git diff --no-index --numstat` 统计，路径相对 `bongo-feiyu/`，无文件删除或新增。

| 文件 | 增删 | 用途 |
|---|---|---|
| README.md | +2/−2 | 更新版本和放大幅度。 |
| lite/BUILD.md | +5/−3 | 说明新画布与原键鼠坐标的关系。 |
| lite/arm_motion.h | +6/−1 | 将手掌和手腕移入桌面坐标，限制发梢遮挡长度。 |
| lite/build.py | +11/−5 | 同步女仆头身和表情、桌面位置、预览尺寸及包版本。 |
| lite/check_portraits.py | +26/−16 | 检查发顶留白、原画比例、肩关节覆盖和眨眼区域。 |
| lite/check_skin.py | +1/−1 | 按新位置检查礼帽肥鱼的前景。 |
| lite/drape.h | +2/−1 | 同步肩宽并将袖子映射到新画布。 |
| lite/feiyu.cpp | +1/−1 | 更新 Win32 画布高度。 |
| lite/portrait_cels.py | +19/−6 | 从可编辑原画生成放大后的头身、眨眼与表情。 |
| lite/preview.html | +9/−6 | 同步网页画布、手臂与遮挡。 |
| lite/README.md | +4/−2 | 记录新版尺寸。 |
| lite/render_preview.py | +6/−5 | 按新画布解码原生演示帧。 |
| lite/seam_test.h | +8/−2 | 核对呼吸时肩关节在身体内及连续衣袖的可见宽度。 |
| lite/tailor.py | +1/−1 | 同步构建期肩关节位置。 |
| lite/test.cpp | +9/−9 | 用新画布坐标验证手指、滚轮和眨眼。 |
| lite/verify_wardrobe.py | +1/−0 | 实测缩放后窗口高度。 |
| lite/wardrobe.py | +5/−5 | 将八套前景轮廓和女仆遮罩与头身对齐。 |
| lite/wardrobe_preview.py | +4/−3 | 更新全景及对照图切片尺寸。 |
| lite/preview/{blink,wardrobe}.png | 替换 2 项 | 更新眨眼和全景预览。 |
| lite/assets/img/standard/hand/0..51.png、standard/up.png、standard/sleeves.png | 替换 54 项 | 重绘键鼠兼容图层与握鼠图集。 |
| lite/assets/img/keyboard/lefthand/{0..14,leftup}.png、righthand/{0..14,rightup}.png | 替换 32 项 | 同步双手键盘姿势。 |

## 三、性能分析

Windows x64、MinGW UCRT `g++ -O2`，612×378。在 `.cache/lite` 按 `lite/BUILD.md` 编译运行 `portrait_demo.exe`，五套形象两模式各 3000 帧共 30000 帧。`advance` 和 `paint` 的均值为键鼠 850.743–960.414 微秒/帧，双手 754.120–871.942 微秒/帧，不含窗口提交。第一组工作集 35196 → 35224 KiB，其余九组首尾一致。女仆两模式各 3000 帧均值为 1212.64 和 1109.37 微秒，上一版为 1170 和 1009.66 微秒，单次测量包含系统负载波动。

头身、表情和遮罩在构建时缩放，运行时每次重绘两臂各算一次遮挡距离。未新增线程、网络、磁盘访问、定时器或系统调用。每个原生 32 位画布增加 58752 字节，放大后的 33 张呼吸缓存占用也随之增加。两包各换装 29 次，独立版均值 14.08 ms、最大 21.15 ms，扩展均值 13.56 ms、最大 18.50 ms。第 9、18、27 次私有提交分别为 19368、19184、19476 KiB 和 18624、19064、18696 KiB。第 27 次较上版分别增加 4028 和 2824 KiB。这是短时采样。

## 四、实机运行记录

- 旧版先在 `python -X utf8 lite/check_portraits.py <旧预览>` 触发 `portrait too narrow`。新包复验通过 10 张待机头身、128 张表情。初次放大后女仆在双手键盘远键测试被遮住 20.8241 像素，调整前景开口后，九套形象最长遮挡为 15.8532 像素，沿用 19 像素上限。
- `python -X utf8 lite/build.py --arms` 输出 `arm path samples=328779`。九套各通过 1120 次伸手和 351 次握鼠采样，检查肩部落在躯干内、袖子连续和掌心位置。`portrait_demo.exe` 输出 `1000 native frames, 738 key checks`。Chrome 测试预览副本返回 `PASS 550 frames, 742 decoded, alpha=255`。查看 `scale.png` 和双模式肩部特写，确认发顶留白与袖口衔接。另导出 500 帧 WebP。
- `python -X utf8 lite/verify_wardrobe.py dist/BongoFeiyu-Mver-Lite-windows-x64-v1.9.4.zip dist/fun.bongo-feiyu-1.9.4.zip` 实测两包窗口 306×189、612×378、1224×756，重启都恢复冬装白龙紫眼和双手键盘模式。解压源码重新构建，两包均 `byte-identical True`。
- Mod 仓 `ruff check bongo-feiyu/lite` 与 `git diff --check -- bongo-feiyu` 通过。主仓只更新文档与索引，运行 `python -m pytest -q tests/test_pr_report_discipline.py`，未跑桌宠全套。运行行为通过独立 Mod 的原生回归和双包实机测试。
