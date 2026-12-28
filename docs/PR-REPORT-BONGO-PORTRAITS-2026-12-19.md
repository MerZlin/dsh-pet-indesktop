# Bongo Cat 1.8.0 连袖与原画头身

## 一、核心特性

接续[原画五官与眨眼](PR-REPORT-BONGO-FACES-2026-12-19.md)。在 Mod 仓 `068ec28` 加本地 1.7.0 工作区基础上合入用户的 `1.7.0-drape` 源码。女仆保留整条连袖，其余服装沿用来包分段衣袖。冬装肥鱼与常服肥龙采用正面原画等比缩放，补齐静态袖子移除后的肩线。冬装肥龙原图只有局部正面，因此沿用完整肥龙的脸和发型，依据冬装图补绘帽子，保留旧冬装底稿中的围巾与衣扣。两个龙形象按服装分别生成白眼和紫眼完整头身。白眼、嘴和口水按参考图用曲线重画。原生与网页共用局部眨眼、快捷表情图层。交付目录为 `artifacts/bongo-wardrobe-1.8.0/`，未更新线上目录或用户配置。

## 二、修改文件说明

主仓 `docs/INDEX.md` +2/−0 登记入口，本报告新增 +59/−0。Mod 仓以 `.scratch/bongo180/before` 对照 `git diff --no-index --numstat`，下表路径相对 `bongo-feiyu/`。无文件删除，新增文本均标记为新增。

| 文件 | 增删 | 改动及用途 |
|---|---|---|
| README.md | +3/−1 | 标明本地候选版，保留历史发布链接。 |
| THIRD_PARTY_NOTICES.md | +2/−0 | 标注手臂和角色素材来源。 |
| requirements.txt | 新增 +2 | 固定本次可复现构建所用 Pillow、NumPy。 |
| lite/BUILD.md | 新增 +48 | 编译、试摆、图层与测量步骤，源码包放在根 README。 |
| lite/README.md | +20/−6 | 运行包的动作说明和素材入口。 |
| lite/arm_motion.h | 新增 +283 | 连续换键、关节求解、握鼠及手势遮挡。 |
| lite/arm_rig.py | 新增 +271 | 统一键位与预览落点，生成兼容图层。 |
| lite/bake_mittens.py | +204/−112 | 为另四套服装输出上臂、前臂与手腕。 |
| lite/build.py | +16/−11 | 生成关节与布料数据，校验头身后构建两个 1.8.0 包。 |
| lite/check_portraits.py | 新增 +81 | 解码包内实际 PNG，检查等比配准、眼线、眨眼范围及表情残留。 |
| lite/check_skin.py | +89/−65 | 验证手势落点、预览图层、原有 Grok 表情及新头身。 |
| lite/drape.h | 新增 +159 | 按姿势绘制女仆袖子和肘窝。 |
| lite/feiyu.cpp | +73/−54 | 接入手臂求解，按服装与眼型加载完整头身，只在眨眼或快捷表情时覆盖。 |
| lite/maid_parts.py | 新增 +162 | 生成袖口和手指按压纹理。 |
| lite/portrait_cels.py | 新增 +251 | 从等比原画烘焙待机、五倍采样白眼及局部动画。 |
| lite/portrait_demo.cpp | 新增 +55 | 导出原生动画和眨眼，测量新形象的绘制成本。 |
| lite/pose_demo.h | 新增 +34 | 录制两种模式的可重复输入轨迹。 |
| lite/preview.html | +363/−67 | 同步原生画面选层和手臂动作，支持慢放演示。 |
| lite/reference_pose.py | 新增 +81 | 采样来包的手势参考。 |
| lite/seam_test.h | 新增 +115 | 检查远端按键伸手过程中的断袖。 |
| lite/tailor.py | 新增 +143 | 生成网页及 C++ 共用的衣料曲线。 |
| lite/test.cpp | +193/−20 | 检查手臂轨迹、眨眼范围、恢复和按键动作。 |
| lite/verify_wardrobe.py | +7/−9 | 对两套龙分别切换白眼和紫眼并检查落盘。 |
| lite/wardrobe.py | +50/−102 | 分离服装头身和外设主题，保留 Grok 的旧图层。 |
| lite/model/fit.py | 新增 +386 | 保留来包 Blender 试摆生成脚本。 |
| lite/model/Feiyu-Fit.blend、fit-front.png、fit-side.png、fit-close.png | 新增二进制 4 项 | 原试摆工程、正面、侧面和手部近景。 |
| lite/portraits/deepseek-reference.png | 新增 PNG | 手臂采样基准。 |
| lite/portraits/art/feiyu_winter.png、gpt.png、gpt_winter.png | 新增 PNG 3 项 | 分别保留毛衣肥鱼、常服龙、补绘冬装龙的完整头身。 |
| lite/assets/img/standard/hand/0..51.png、up.png、sleeves.png | 二进制替换 54 项 | 来包的 52 键、抬手和握鼠图集。 |
| lite/assets/img/keyboard/lefthand/{0..14,leftup}.png、righthand/{0..14,rightup}.png | 二进制替换 32 项 | 双手各 15 个键位及抬手。 |
| lite/preview/blink.png、wardrobe.png | 新增、替换各 1 项 | 原生眨眼特写与双模式全景。 |

## 三、性能分析

Windows x64，Python 3.12、Pillow 12.3.0、NumPy 2.5.4、MinGW-w64 UCRT `g++ -O2`，画布 612×354。分别在原始连袖版和新版运行 `python -X utf8 lite/build.py --arms`。原生 `Model.advance` 和 `paint` 各模式 3000 帧，包含手臂计算与合成，不含窗口提交。女仆键鼠和双手键盘均值从 1090.21、969.137 到 1081.99、1000.63 微秒/帧。单次测试有调度波动，不能据此判断速度变化。

按 `lite/BUILD.md` 在 `.cache/lite` 编译运行 `portrait_demo.exe`。三套新形象含两种龙眼共五组，每模式每组 3000 帧，共 30000 帧。键鼠均值 916.684–953.715 微秒/帧，双手 818.348–860.019 微秒/帧。首组工作集 26576 → 26600 KiB，其余九组起止一致。白眼绘制、缩放和差分在构建时执行。运行时在换装或切换眼型时加载一张对应头身，8.4 秒内三次眨眼，每次 175 毫秒，沿用原计时器。手臂在绘制帧求解。未新增常驻线程、网络、运行时磁盘访问或系统调用。独立版 ZIP 比来包源码重建结果增加 213786 字节，扩展增加 213774 字节。

真实窗口各 17 次换装，独立版均值 13.00 ms、最大 19.98 ms，扩展均值 11.84 ms、最大 18.40 ms。第 5、10、15 次的私有提交分别为 15204、16232、16104 KiB 和 15148、15220、15396 KiB。该样本仅代表短时切换。

## 四、实机运行记录

- `python -X utf8 lite/check_portraits.py <旧版预览>` 先出现 `shifted or stretched head`、`missing ink in resting face` 和 `missing portrait`。新包构建通过 `Verified 5 complete resting portraits, independent blink masks and 48 expression frames`。两个解压目录执行 `python -X utf8 lite/check_skin.py <目录>` 均输出 `Verified 5 outfits, 3 peripherals and 399 preview layers`，通过 117 个握鼠姿势和 82 个拍键方向检查。
- `python -X utf8 lite/build.py --arms` 输出 `arm path samples=328779`，删除、退格、回车两模式 672 和 448 次采样通过。原版和新版各 360 帧女仆动作完全一致。两模式女仆及 Grok 的 36 张原生画廊样本也逐像素一致。
- `portrait_demo.exe` 输出 `1000 native frames, 410 key checks`。10 组眨眼首尾、两次半闭分别一致。复查 `comparison.png`、`blink.png`、`expressions.png` 和 `wardrobe.png`，确认两套龙的空洞眼有清晰边线和两道口水，冬装肥鱼保留原画蓝眼和发际。双模式并排导出 500 帧 WebP。Chrome 无头运行解压包预览的测试副本，通过本机回环地址回传 `PASS 350 frames, 399 decoded, alpha=253`。
- `python -X utf8 lite/verify_wardrobe.py dist/BongoFeiyu-Mver-Lite-windows-x64-v1.8.0.zip dist/fun.bongo-feiyu-1.8.0.zip` 在临时目录运行真实 Win32 控件，缩放得到 306×177、1224×708、612×354。输出 `Standalone keyboard restart restored GPT winter/purple` 和 `DLC keyboard restart restored GPT winter/purple`。保留测试历史计数，未操作用户安装目录。
- 最终源码 ZIP 共 265 项，校验 CRC 后在干净目录重建，两个 ZIP 均 `byte-identical True`。Mod 仓 `ruff check bongo-feiyu/lite`、`git diff --check -- bongo-feiyu` 通过。运行逻辑均位于独立 Mod 仓，已跑其完整原生回归和双包实机验证。桌宠主仓只改报告与索引，执行 `python -m pytest -q tests/test_pr_report_discipline.py`，未重跑桌宠全套。
