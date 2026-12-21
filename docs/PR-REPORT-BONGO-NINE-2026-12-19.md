# Bongo Cat 1.9.0 九套形象

## 一、核心特性

承接[1.8.0 完整头身](PR-REPORT-BONGO-PORTRAITS-2026-12-19.md)。Grok 按正面原画保留皇冠、蓝眼和尖牙。用用户提供的四张三视图新增星猫、橙花、礼帽肥鱼和黑猫。五套均保留原画待机脸，移除固定手后补绘肩部，适配现有手臂骨架。礼帽肥鱼沿用鲸鱼桌面，另三套分别有星光、花朵、睡眠主题。新选项追加在原五套后面，沿用原有配置键。交付在 `artifacts/bongo-wardrobe-1.9.0/`，保留上版产物，未发布或覆盖用户安装。

## 二、修改文件说明

主仓 `docs/INDEX.md` +2/−0 登记入口，本报告新增 +43/−0。Mod 仓 `main` 的本地 1.8.0 工作区为基线，按 `.scratch/bongo190/before` 与 `git diff --no-index --numstat` 计算，以下路径相对 `bongo-feiyu/`。无删除文件。

| 文件 | 增删 | 用途 |
|---|---|---|
| README.md | +2/−2 | 更新本地候选版本和换装范围。 |
| THIRD_PARTY_NOTICES.md | +2/−0 | 标记用户参考图和补绘内容。 |
| lite/BUILD.md | +5/−5 | 说明新表情和演示入口，源码包根 README 同步。 |
| lite/README.md | +6/−6 | 列明九套形象及外设。 |
| lite/bake_mittens.py | +18/−1 | 定义四套衣袖的配色和刺绣。 |
| lite/build.py | +2/−2 | 双包版本及扩展说明。 |
| lite/check_portraits.py | +31/−1 | 对照原画检查五套头身、眨眼范围及动态表情。 |
| lite/check_skin.py | +7/−9 | 遍历所有服装与主题，移除旧 Grok 贴片约束。 |
| lite/feiyu.cpp | +9/−6 | 扩展换装列表，所有角色待机均直接绘制完整头身。 |
| lite/portrait_cels.py | +113/−15 | 五套眼睑、鬓发和嘴型分别配准，Grok 保留尖牙笑嘴。 |
| lite/portrait_demo.cpp | +7/−9 | 验证九套键位并采集五套动作和绘制耗时。 |
| lite/preview.html | +3/−3 | 离线选择与原生主题、眨眼一致。 |
| lite/test.cpp | +11/−6 | 逐套验证原生资源、滚轮颜色和闭眼复位。 |
| lite/verify_wardrobe.py | +4/−4 | 真实窗口逐项切换九套形象并核对保存。 |
| lite/wardrobe.py | +34/−129 | 删除旧 Grok 裁切逻辑，生成新键鼠主题及徽记。 |
| lite/wardrobe_preview.py | +3/−3 | 原生画廊纳入全套角色与双龙的可选眼型。 |
| lite/portraits/art/{grok,starcat,marigold,feiyu_hat,nightcat}.png | 新增 5 项 | 黑金礼服、星辉异瞳、橙花、礼帽肥鱼与黑猫正面透明头身。 |
| lite/preview/blink.png、wardrobe.png | 替换 2 项 | 原生眨眼特写与全套双模式对照。 |

## 三、性能分析

Windows x64、Python 3.12、Pillow 12.3.0、NumPy 2.5.4、MinGW UCRT `g++ -O2`。按 `lite/BUILD.md` 运行 `portrait_demo.exe`，五套更新形象 × 两模式 × 3000 帧，共 30000 帧。612×354 原生 `advance` 与 `paint` 均值在键鼠模式为 920.549–962.262 微秒/帧，双手模式为 817.771–891.013 微秒/帧，不含窗口提交。第一组工作集从 31896 到 31924 KiB，其余九组起止一致。女仆两模式各 3000 帧均值 1083.59 和 987.81 微秒。

新绘制路径在构建时生成图层，运行时只在切换时载入所选角色。待机沿用每 8.4 秒三次眨眼的定时逻辑，未增加运行期间的线程、网络、磁盘访问或系统调用。独立包较 1.8.0 增加 3672556 字节，扩展包增加 3672586 字节。独立版、扩展版各换装 29 次，均值分别为 12.36 和 12.38 ms，最大 15.41 和 15.82 ms。第 9、18、27 次私有提交分别为 15292、16740、15372 KiB 与 16028、17108、15336 KiB。这是短时测量。

## 四、实机运行记录

- 对 1.8.0 执行 `python -X utf8 lite/check_portraits.py <旧预览>`，先报 `grok still uses detached eyes` 和四项 `missing outfit`。新版 `python -X utf8 lite/build.py --arms` 输出 `Verified 10 complete resting portraits, independent blink masks and 128 expression frames`。女仆 360 帧动作文件摘要与 1.8.0 相同。
- 双包解压后 `python -X utf8 lite/check_skin.py <目录>` 均输出 `Verified 9 outfits, 6 peripherals and 750 preview layers`。`portrait_demo.exe` 输出 `1000 native frames, 738 key checks`。十组眨眼首尾与两次半闭分别相同。复核合照、眨眼和双模式画面，生成 500 帧并排 WebP。Chrome 无头运行离线预览测试副本，经本机回环返回 `PASS 550 frames, 750 decoded, alpha=255`。
- `python -X utf8 lite/verify_wardrobe.py dist/BongoFeiyu-Mver-Lite-windows-x64-v1.9.0.zip dist/fun.bongo-feiyu-1.9.0.zip` 实测两包尺寸均为 306×177、1224×708、612×354。输出 `Standalone keyboard restart restored GPT winter/purple` 与 `DLC keyboard restart restored GPT winter/purple`。核对历史统计保留，测试仅使用解压副本。
- 源码 ZIP 共 270 项，CRC 校验后在新目录运行构建，两个 ZIP 均 `byte-identical True`。Mod 仓 `ruff check bongo-feiyu/lite`、`git diff --check -- bongo-feiyu` 通过。桌宠主仓只变更报告和索引，运行 `python -m pytest -q tests/test_pr_report_discipline.py`，未重跑桌宠全套。运行行为已通过独立 Mod 的原生回归和实机测试。
