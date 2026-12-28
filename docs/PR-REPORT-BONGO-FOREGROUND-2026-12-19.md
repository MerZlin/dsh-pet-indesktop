# Bongo Cat 1.9.3 肘部比例与前景遮挡

## 一、核心特性

承接[手臂比例](PR-REPORT-BONGO-ELBOW-2026-12-19.md)。九套形象按肩到肘、肘到腕两段的长度之和计算，大臂占 40%，小臂占 60%，不含手掌。折臂时限制手腕角度并重新计算指尖落点。女仆保留原遮罩，其余八套分别沿发梢、肩饰和衣领绘制前景轮廓，允许小臂伸到身前。交付在 `artifacts/bongo-wardrobe-1.9.3/`，旧版和已安装配置保留。

## 二、修改文件说明

主仓 `docs/INDEX.md` +2/−0 登记入口，本报告新增 +126/−0。Mod 仓与 `.scratch/bongo193/before` 的 1.9.2 工作区用 `git diff --no-index --numstat` 比较。以下路径相对 `bongo-feiyu/`，无文件增删。

| 文件 | 增删 | 用途 |
|---|---|---|
| README.md | +2/−2 | 更新版本及效果介绍。 |
| lite/BUILD.md | +2/−2 | 说明关节计算、前景轮廓与不对称发梢。 |
| lite/arm_motion.h | +1/−1 | 将非女仆小臂的前景开口向腕部收，减少发梢穿插。 |
| lite/build.py | +1/−1 | 设置双包版本。 |
| lite/check_skin.py | +9/−4 | 检查待机比例、礼帽肥鱼前发与衣领透明度。 |
| lite/drape.h | +10/−12 | 使用余弦定理求肘部位置，限制手腕弯折。 |
| lite/preview.html | +9/−9 | 同步姿势与前景开口。 |
| lite/README.md | +2/−2 | 说明大臂和小臂比例。 |
| lite/seam_test.h | +2/−0 | 在伸手及握鼠采样中核验比例。 |
| lite/tailor.py | +16/−20 | 同步构建期的关节、衣袖与指尖定位。 |
| lite/test.cpp | +13/−9 | 核对待机和换键途中的两段长度，适配小臂的伸展范围。 |
| lite/wardrobe.py | +22/−7 | 按各自原画定义八套形象的前景边界。 |
| lite/preview/wardrobe.png | 二进制替换 | 更新原生双模式全景。 |
| lite/assets/img/ 下列图片 | 二进制替换 86 项 | 重新生成握鼠、抬手及按键图层，匹配新肘部位置。 |

- `standard/sleeves.png`
- `standard/up.png`
- `keyboard/lefthand/0.png`
- `keyboard/lefthand/1.png`
- `keyboard/lefthand/10.png`
- `keyboard/lefthand/11.png`
- `keyboard/lefthand/12.png`
- `keyboard/lefthand/13.png`
- `keyboard/lefthand/14.png`
- `keyboard/lefthand/2.png`
- `keyboard/lefthand/3.png`
- `keyboard/lefthand/4.png`
- `keyboard/lefthand/5.png`
- `keyboard/lefthand/6.png`
- `keyboard/lefthand/7.png`
- `keyboard/lefthand/8.png`
- `keyboard/lefthand/9.png`
- `keyboard/lefthand/leftup.png`
- `keyboard/righthand/0.png`
- `keyboard/righthand/1.png`
- `keyboard/righthand/10.png`
- `keyboard/righthand/11.png`
- `keyboard/righthand/12.png`
- `keyboard/righthand/13.png`
- `keyboard/righthand/14.png`
- `keyboard/righthand/2.png`
- `keyboard/righthand/3.png`
- `keyboard/righthand/4.png`
- `keyboard/righthand/5.png`
- `keyboard/righthand/6.png`
- `keyboard/righthand/7.png`
- `keyboard/righthand/8.png`
- `keyboard/righthand/9.png`
- `keyboard/righthand/rightup.png`
- `standard/hand/0.png`
- `standard/hand/1.png`
- `standard/hand/10.png`
- `standard/hand/11.png`
- `standard/hand/12.png`
- `standard/hand/13.png`
- `standard/hand/14.png`
- `standard/hand/15.png`
- `standard/hand/16.png`
- `standard/hand/17.png`
- `standard/hand/18.png`
- `standard/hand/19.png`
- `standard/hand/2.png`
- `standard/hand/20.png`
- `standard/hand/21.png`
- `standard/hand/22.png`
- `standard/hand/23.png`
- `standard/hand/24.png`
- `standard/hand/25.png`
- `standard/hand/26.png`
- `standard/hand/27.png`
- `standard/hand/28.png`
- `standard/hand/29.png`
- `standard/hand/3.png`
- `standard/hand/30.png`
- `standard/hand/31.png`
- `standard/hand/32.png`
- `standard/hand/33.png`
- `standard/hand/34.png`
- `standard/hand/35.png`
- `standard/hand/36.png`
- `standard/hand/37.png`
- `standard/hand/38.png`
- `standard/hand/39.png`
- `standard/hand/4.png`
- `standard/hand/40.png`
- `standard/hand/41.png`
- `standard/hand/42.png`
- `standard/hand/43.png`
- `standard/hand/44.png`
- `standard/hand/45.png`
- `standard/hand/46.png`
- `standard/hand/47.png`
- `standard/hand/48.png`
- `standard/hand/49.png`
- `standard/hand/5.png`
- `standard/hand/50.png`
- `standard/hand/51.png`
- `standard/hand/6.png`
- `standard/hand/7.png`
- `standard/hand/8.png`
- `standard/hand/9.png`

## 三、性能分析

Windows x64，MinGW UCRT `g++ -O2`，612×354。按 `lite/BUILD.md` 编译并运行 `portrait_demo.exe`。五套形象、两种模式各 3000 帧，共 30000 帧。`advance` 与 `paint` 不含窗口提交，键鼠均值 854.465–1018.55 微秒/帧，双手 721.436–820.988 微秒/帧。首组工作集 31652 → 31680 KiB，其余九组首尾一致。女仆各 3000 帧分别为 1170 和 1009.66 微秒/帧，前版 1132.02 和 1032.53 微秒/帧。短测含系统负载波动。

每个重绘帧计算两次关节位置，遮罩在构建时生成。未新增运行时系统调用、网络、磁盘、线程、定时器或常驻缓冲。两包各换装 29 次，独立版均值 12.91 ms，最大 42.37 ms，扩展均值 12.25 ms，最大 23.77 ms。第 9、18、27 次私有提交分别为 15876、15700、15448 KiB 和 15544、15748、15872 KiB。

## 四、实机运行记录

- 先运行 `python -X utf8 lite/check_skin.py <旧包目录>`，旧求解器触发 `AssertionError: ((193, 281), 30.358278997665078, 34.27919801289563)`。默认握鼠零呼吸时新版两段为 26.36 和 39.54 像素。两包解压后均输出 `Verified 9 outfits, 6 peripherals and 742 preview layers`。对照 `shoulders.png` 核对礼帽肥鱼两侧发梢及星猫肩饰。
- `python -X utf8 lite/build.py --arms` 输出 `arm path samples=328779`。九套各通过 1120 次伸手与 351 次握鼠采样。`portrait_demo.exe` 输出 `1000 native frames, 738 key checks`。Chrome 预览检查握鼠与键盘比例后返回 `PASS 550 frames, 742 decoded, alpha=255`，另导出 500 帧 WebP。
- `python -X utf8 lite/verify_wardrobe.py dist/BongoFeiyu-Mver-Lite-windows-x64-v1.9.3.zip dist/fun.bongo-feiyu-1.9.3.zip` 实测两包窗口 306×177、1224×708、612×354。重启均恢复冬装白龙紫眼和双手键盘模式。源码压缩包解压重建，两包均 `byte-identical True`。
- Mod 仓 `ruff check bongo-feiyu/lite` 与 `git diff --check -- bongo-feiyu` 通过。主仓只更新报告和索引，运行 `python -m pytest -q tests/test_pr_report_discipline.py`，未跑桌宠全套。运行行为由独立 Mod 原生测试和双包实机覆盖。
