# Bongo Cat 1.9.2 手臂比例

## 一、核心特性

接续[全套连袖](PR-REPORT-BONGO-SLEEVES-2026-12-19.md)。九套服装的肘部向肩头收拢。手腕接近肩部或伸到最远处时逐步减小偏移。手掌目标、手腕朝向和袖口大小保持不变。交付在 `artifacts/bongo-wardrobe-1.9.2/`，旧包与用户配置保留。

## 二、修改文件说明

主仓 `docs/INDEX.md` +2/−0 登记入口，本报告新增 +111/−0。Mod 仓以 `.scratch/bongo192/before` 的 1.9.1 工作区为基线，按 `git diff --no-index --numstat` 统计。以下路径相对 `bongo-feiyu/`，无增删文件。

| 文件 | 增删 | 用途 |
|---|---|---|
| README.md | +2/−2 | 标明本地版本和比例变化。 |
| lite/BUILD.md | +3/−1 | 说明三端肘部偏移规则。 |
| lite/README.md | +3/−1 | 记录九套服装的效果。 |
| lite/build.py | +1/−1 | 双包版本设为 1.9.2。 |
| lite/check_skin.py | +14/−0 | 限定四个待机姿势的两段长度及手掌位置。 |
| lite/drape.h | +6/−4 | 原生程序根据肩腕距离调整肘部。 |
| lite/preview.html | +5/−4 | 浏览器采用相同偏移。 |
| lite/tailor.py | +6/−3 | 同步兼容贴图与试摆使用的解算。 |
| lite/test.cpp | +11/−0 | 原生回归覆盖握鼠和两种键盘待机。 |
| lite/preview/wardrobe.png | 二进制替换 | 从新版原生帧更新双模式对照。 |
| lite/assets/img/ 下列文件 | 二进制替换 74 项 | 重新烘焙握鼠图集、抬手和落键图片以匹配新比例。 |

- `standard/sleeves.png`
- `standard/up.png`
- `keyboard/lefthand/0.png`
- `keyboard/lefthand/1.png`
- `keyboard/lefthand/10.png`
- `keyboard/lefthand/11.png`
- `keyboard/lefthand/12.png`
- `keyboard/lefthand/13.png`
- `keyboard/lefthand/2.png`
- `keyboard/lefthand/3.png`
- `keyboard/lefthand/5.png`
- `keyboard/lefthand/6.png`
- `keyboard/lefthand/7.png`
- `keyboard/lefthand/8.png`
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
- `keyboard/righthand/5.png`
- `keyboard/righthand/6.png`
- `keyboard/righthand/7.png`
- `keyboard/righthand/8.png`
- `keyboard/righthand/9.png`
- `keyboard/righthand/rightup.png`
- `standard/hand/10.png`
- `standard/hand/11.png`
- `standard/hand/12.png`
- `standard/hand/15.png`
- `standard/hand/16.png`
- `standard/hand/17.png`
- `standard/hand/18.png`
- `standard/hand/19.png`
- `standard/hand/20.png`
- `standard/hand/21.png`
- `standard/hand/22.png`
- `standard/hand/23.png`
- `standard/hand/24.png`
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

Windows x64，MinGW UCRT `g++ -O2`，612×354。在 `.cache/lite` 按 `lite/BUILD.md` 运行 `portrait_demo.exe`，五套形象、两模式各 3000 帧，共 30000 帧。`advance` 和 `paint` 不含窗口提交，键鼠均值 844.285–988.522 微秒/帧，双手 732.382–814.256 微秒/帧。第一组工作集 31640 → 31668 KiB，其余九组首尾一致。女仆两模式各 3000 帧均值 1132.02 和 1032.53 微秒，前版为 1119.50 和 998.927 微秒。各一次短测，包含系统负载波动。

每次重绘对两条手臂各计算一次受限偏移，复用原有肩腕距离，无新增系统调用、网络、文件读取、线程、计时器或持久缓冲。两包各换装 29 次，独立版平均 13.05 ms、最大 17.97 ms，扩展平均 12.73 ms、最大 16.67 ms。第 9、18、27 次的私有提交分别为 15380、16232、16000 KiB 和 16056、15352、16160 KiB。

## 四、实机运行记录

- `python -X utf8 lite/check_skin.py <旧版解压目录>` 在旧解算上先报 `AssertionError: ((193, 281), 38.12561455186753, 26.219614825269325)`。以默认握鼠点和零呼吸偏移测量，新版大臂 30.36、小臂 34.28 像素。画面右侧键盘手从 30.35、18.91 变为 24.82、24.07 像素。用 `starcat.png` 核对星猫和女仆袖子轮廓。
- `python -X utf8 lite/build.py --arms` 输出 `arm path samples=328779`。九套各完成 1120 次伸手和 351 次握鼠采样。`portrait_demo.exe` 输出 `1000 native frames, 738 key checks`，导出 500 帧双模式 WebP。Chrome 预览测试核对肘部比例后返回 `PASS 550 frames, 742 decoded, alpha=255`。
- `python -X utf8 lite/verify_wardrobe.py dist/BongoFeiyu-Mver-Lite-windows-x64-v1.9.2.zip dist/fun.bongo-feiyu-1.9.2.zip` 两包实测窗口 306×177、1224×708、612×354，重启均恢复冬装白龙紫眼和双手键盘模式。源码压缩包解压后重建，两个 ZIP 均 `byte-identical True`。
- Mod 仓 `ruff check bongo-feiyu/lite` 和 `git diff --check -- bongo-feiyu` 通过。主仓只改文档和索引，执行 `python -m pytest -q tests/test_pr_report_discipline.py`，未跑桌宠全套。运行行为由独立 Mod 原生测试和双包实测覆盖。
