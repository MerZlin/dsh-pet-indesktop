# 旅行肥鱼 2.2.0 与肥鱼 Bongo Cat 1.9.4 发布记录

2026-12-19 构建，2026-12-20 完成回下载复核。主仓基线 `bfdd098f`，保留已有的未提交工作。参见[文档索引](INDEX.md)、[旅行手账旧版](PR-REPORT-PETCORE-TRAVEL-FROG-MOD-2026-12-15.md)和[九套形象配准](PR-REPORT-BONGO-BUST-2026-12-19.md)。

## 一、核心特性

旅行扩展沿用 `fun.travel` 和原有存档结构。修正小屋素材的镜像方向。杂货铺按便当、护符、家具、福引分区。打开行囊可以选取和取出食物与护身符，缺货能跳转购买，返回保留选择。Windows 独立版复用同一份手账，手机版复用相同插画。Setup 新增可选 Bongo Cat 扩展，校验固定版本的 ZIP 摘要、清单和运行文件。

[旅行 2.2.0](https://github.com/MerZlin/dsh-pet-mod/releases/tag/travel-feiyu-v2.2.0) 发布桌宠扩展、独立 Windows ZIP 和 APK。[Bongo Cat 1.9.4](https://github.com/MerZlin/dsh-pet-mod/releases/tag/bongo-feiyu-v1.9.4) 发布扩展、独立 Windows ZIP 与两份预览。DLC 索引已同步。[远程校验记录](https://github.com/MerZlin/dsh-pet-mod/tree/dlc-travel-2.2.0-bongo-1.9.4)对应 `b41a81c`。

## 二、修改文件说明

按 `git diff --numstat` 统计本轮增量。扩展相对 `examples/petcore-mods/fun.travel/`，Mod 仓的 `travel-feiyu/mod/fun.travel/` 同步同名文件。无删除文件。

| 路径 | 增删 | 原因 |
|---|---|---|
| `host/panel.py` | +279/−245 | 增加背包、货架、商品详情和补货返回，复用格子和图标缓存。 |
| `host/room_canvas.py` | +5/−1 | 让原生朝左的素材在右行时翻转。 |
| `host/factory.py` | +2/−2 | 更新扩展注册名称。 |
| `host/engine.py` | +2/−2 | 更新来信提示用词。 |
| `host/runtime.py` | +2/−2 | 更新停用提示。 |
| `host/settings_page.py` | +6/−6 | 同步标题、开关及搜索词。 |
| `host/store.py` | +1/−1 | 更新模块说明。 |
| `mod.json` | +3/−3 | 升级版本、摘要和显示名。 |
| `resources/data/travel_catalog.json` | +26/−13 | 为 13 件原来缺图的随身物品添加图片路径。 |
| `resources/images/market/`（新增） | 16 个 WebP，220404 字节 | 自绘背包、遮棚、木板、五种食物、四种护符和四种车票。 |
| `examples/petcore-mods/README.md` | +1/−1 | 更新示例清单。 |
| `packaging/petcore.iss` | +33/−4 | 两项默认不勾选，保护已有高版本、配置和授权标记。 |
| `scripts/build_petcore.ps1` | +17/−0 | 验证发行包并放到隔离构建目录供安装器取用。 |
| `tests/test_petcore_travel_mod.py` | +44/−3 | 核对改名、翻转、打包回跳和安装任务。 |
| `docs/INDEX.md` | +2/−0 | 登记报告。 |
| `docs/PETCORE-LOG.md` | +6/−0 | 记录 L224 交付边界。 |
| `docs/PETCORE-LOG-INDEX.md` | +1/−0 | 增加 L224 索引。 |
| 本报告（新增） | +241/−0 | 保存复验过程。 |

Mod 仓以 `068ec28..de7e300` 为范围。`07b5edc` 发布本机已有的 Bongo 1.9.4 成果，`d02226a` 为旅行发行点，`1dbf848` 同步下载项，`b41a81c` 校验并发布清单。最后 `de7e300` 移除一行未使用的目录读取，已发布的旅行安装文件仍对应 `d02226a`。以下逐文件列出变动，二进制以 Git 的 `-` 记录。

<details><summary>Mod 仓文件及用途</summary>

| 文件 | 增 / 删 | 用途 |
|---|---|---|
| `.github/workflows/build-travel-apk.yml` | 9 / 19 | 更新打包版本与正式发布校验 |
| `.github/workflows/build-travel-exe.yml` | 4 / 4 | 更新打包版本与正式发布校验 |
| `.github/workflows/publish-journal-dlc.yml` | 46 / 0 | 验证发布包和两份清单的回下载后写入校验标签 |
| `README.md` | 8 / 8 | 同步发行说明、依赖或素材许可 |
| `bongo-feiyu/README.md` | 6 / 0 | 同步发行说明、依赖或素材许可 |
| `bongo-feiyu/THIRD_PARTY_NOTICES.md` | 4 / 0 | 同步发行说明、依赖或素材许可 |
| `bongo-feiyu/lite/BUILD.md` | 52 / 0 | 同步发行说明、依赖或素材许可 |
| `bongo-feiyu/lite/README.md` | 33 / 8 | 同步发行说明、依赖或素材许可 |
| `bongo-feiyu/lite/arm_motion.h` | 235 / 0 | 同步 1.9.4 九套服饰、手臂运动及原生渲染构建 |
| `bongo-feiyu/lite/arm_rig.py` | 271 / 0 | 同步 1.9.4 九套服饰、手臂运动及原生渲染构建 |
| `bongo-feiyu/lite/assets/config.json` | 129 / 129 | 同步 1.9.4 九套服饰、手臂运动及原生渲染构建 |
| `bongo-feiyu/lite/assets/config_keyboard.json` | 129 / 129 | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/config_standard.json` | 129 / 129 | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/lefthand/0.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/lefthand/1.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/lefthand/10.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/lefthand/11.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/lefthand/12.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/lefthand/13.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/lefthand/14.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/lefthand/2.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/lefthand/3.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/lefthand/4.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/lefthand/5.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/lefthand/6.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/lefthand/7.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/lefthand/8.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/lefthand/9.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/lefthand/leftup.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/righthand/0.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/righthand/1.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/righthand/10.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/righthand/11.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/righthand/12.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/righthand/13.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/righthand/14.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/righthand/2.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/righthand/3.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/righthand/4.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/righthand/5.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/righthand/6.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/righthand/7.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/righthand/8.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/righthand/9.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/keyboard/righthand/rightup.png` | - / - | 更新双手键盘姿态和袖口 |
| `bongo-feiyu/lite/assets/img/motion/body.png` | - / - | 同步 1.9.4 九套服饰、手臂运动及原生渲染构建 |
| `bongo-feiyu/lite/assets/img/standard/hand/0.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/1.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/10.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/11.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/12.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/13.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/14.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/15.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/16.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/17.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/18.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/19.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/2.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/20.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/21.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/22.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/23.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/24.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/25.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/26.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/27.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/28.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/29.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/3.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/30.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/31.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/32.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/33.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/34.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/35.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/36.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/37.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/38.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/39.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/4.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/40.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/41.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/42.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/43.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/44.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/45.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/46.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/47.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/48.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/49.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/5.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/50.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/51.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/6.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/7.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/8.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/hand/9.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/sleeves.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/assets/img/standard/up.png` | - / - | 更新键鼠模式握鼠姿势和袖口 |
| `bongo-feiyu/lite/bake_mittens.py` | 150 / 88 | 同步 1.9.4 九套服饰、手臂运动及原生渲染构建 |
| `bongo-feiyu/lite/build.py` | 59 / 19 | 同步 1.9.4 九套服饰、手臂运动及原生渲染构建 |
| `bongo-feiyu/lite/check_portraits.py` | 121 / 0 | 提供九套形象的头身、眨眼和表情配准 |
| `bongo-feiyu/lite/check_skin.py` | 123 / 22 | 校验触键、握鼠、换装和肩部遮挡 |
| `bongo-feiyu/lite/drape.h` | 160 / 0 | 同步 1.9.4 九套服饰、手臂运动及原生渲染构建 |
| `bongo-feiyu/lite/feiyu.cpp` | 212 / 105 | 同步 1.9.4 九套服饰、手臂运动及原生渲染构建 |
| `bongo-feiyu/lite/maid_parts.py` | 162 / 0 | 同步 1.9.4 九套服饰、手臂运动及原生渲染构建 |
| `bongo-feiyu/lite/model/Feiyu-Fit.blend` | - / - | 保留三维试摆及手臂配准参考 |
| `bongo-feiyu/lite/model/fit-close.png` | - / - | 保留三维试摆及手臂配准参考 |
| `bongo-feiyu/lite/model/fit-front.png` | - / - | 保留三维试摆及手臂配准参考 |
| `bongo-feiyu/lite/model/fit-side.png` | - / - | 保留三维试摆及手臂配准参考 |
| `bongo-feiyu/lite/model/fit.py` | 386 / 0 | 保留三维试摆及手臂配准参考 |
| `bongo-feiyu/lite/portrait_cels.py` | 362 / 0 | 提供九套形象的头身、眨眼和表情配准 |
| `bongo-feiyu/lite/portrait_demo.cpp` | 53 / 0 | 提供九套形象的头身、眨眼和表情配准 |
| `bongo-feiyu/lite/portraits/art/feiyu_hat.png` | - / - | 提供九套形象的头身、眨眼和表情配准 |
| `bongo-feiyu/lite/portraits/art/feiyu_winter.png` | - / - | 提供九套形象的头身、眨眼和表情配准 |
| `bongo-feiyu/lite/portraits/art/gpt.png` | - / - | 提供九套形象的头身、眨眼和表情配准 |
| `bongo-feiyu/lite/portraits/art/gpt_winter.png` | - / - | 提供九套形象的头身、眨眼和表情配准 |
| `bongo-feiyu/lite/portraits/art/grok.png` | - / - | 提供九套形象的头身、眨眼和表情配准 |
| `bongo-feiyu/lite/portraits/art/marigold.png` | - / - | 提供九套形象的头身、眨眼和表情配准 |
| `bongo-feiyu/lite/portraits/art/nightcat.png` | - / - | 提供九套形象的头身、眨眼和表情配准 |
| `bongo-feiyu/lite/portraits/art/starcat.png` | - / - | 提供九套形象的头身、眨眼和表情配准 |
| `bongo-feiyu/lite/portraits/deepseek-reference.png` | - / - | 提供九套形象的头身、眨眼和表情配准 |
| `bongo-feiyu/lite/portraits/faces/feiyu_winter.png` | - / - | 提供九套形象的头身、眨眼和表情配准 |
| `bongo-feiyu/lite/portraits/faces/gestures.png` | - / - | 提供九套形象的头身、眨眼和表情配准 |
| `bongo-feiyu/lite/portraits/faces/gpt.png` | - / - | 提供九套形象的头身、眨眼和表情配准 |
| `bongo-feiyu/lite/portraits/faces/gpt_purple.png` | - / - | 提供九套形象的头身、眨眼和表情配准 |
| `bongo-feiyu/lite/portraits/faces/grok.png` | - / - | 提供九套形象的头身、眨眼和表情配准 |
| `bongo-feiyu/lite/portraits/feiyu_winter.png` | - / - | 提供九套形象的头身、眨眼和表情配准 |
| `bongo-feiyu/lite/portraits/gpt.png` | - / - | 提供九套形象的头身、眨眼和表情配准 |
| `bongo-feiyu/lite/portraits/gpt_winter.png` | - / - | 提供九套形象的头身、眨眼和表情配准 |
| `bongo-feiyu/lite/portraits/grok.png` | - / - | 提供九套形象的头身、眨眼和表情配准 |
| `bongo-feiyu/lite/pose_demo.h` | 34 / 0 | 同步 1.9.4 九套服饰、手臂运动及原生渲染构建 |
| `bongo-feiyu/lite/preview.html` | 367 / 0 | 发布形象预览与姿势检查 |
| `bongo-feiyu/lite/preview/blink.png` | - / - | 发布形象预览与姿势检查 |
| `bongo-feiyu/lite/preview/wardrobe.png` | - / - | 发布形象预览与姿势检查 |
| `bongo-feiyu/lite/reference_pose.py` | 81 / 0 | 同步 1.9.4 九套服饰、手臂运动及原生渲染构建 |
| `bongo-feiyu/lite/render_preview.py` | 6 / 5 | 发布形象预览与姿势检查 |
| `bongo-feiyu/lite/seam_test.h` | 123 / 0 | 校验触键、握鼠、换装和肩部遮挡 |
| `bongo-feiyu/lite/tailor.py` | 162 / 0 | 同步 1.9.4 九套服饰、手臂运动及原生渲染构建 |
| `bongo-feiyu/lite/test.cpp` | 338 / 18 | 校验触键、握鼠、换装和肩部遮挡 |
| `bongo-feiyu/lite/verify_wardrobe.py` | 166 / 0 | 校验触键、握鼠、换装和肩部遮挡 |
| `bongo-feiyu/lite/wardrobe.py` | 248 / 0 | 同步 1.9.4 九套服饰、手臂运动及原生渲染构建 |
| `bongo-feiyu/lite/wardrobe_preview.py` | 41 / 0 | 发布形象预览与姿势检查 |
| `bongo-feiyu/requirements.txt` | 2 / 0 | 同步发行说明、依赖或素材许可 |
| `dlc-index.json` | 36 / 34 | 登记四个下载项目的版本、地址、长度和摘要 |
| `travel-feiyu/README.md` | 5 / 3 | 同步发行说明、依赖或素材许可 |
| `travel-feiyu/desktop/build_exe.ps1` | 1 / 1 | 更新旅行打包版本 |
| `travel-feiyu/mobile/package-lock.json` | 2 / 2 | 更新旅行打包版本 |
| `travel-feiyu/mobile/package.json` | 1 / 1 | 更新旅行打包版本 |
| `travel-feiyu/mobile/src/styles.css` | 23 / 0 | 适配手机触控尺寸、选中和背包插画 |
| `travel-feiyu/mobile/src/ui/App.ts` | 92 / 118 | 移动端行囊、商品选购和状态恢复 |
| `travel-feiyu/mobile/src/ui/RoomCanvas.ts` | 1 / 1 | 移动端修正镜像朝向 |
| `travel-feiyu/mobile/tests/engine.test.mjs` | 3 / 2 | 验证所有随身物品和货架图完整 |
| `travel-feiyu/mod/fun.travel/host/engine.py` | 2 / 2 | 将上述手账实现及资源同步到独立端 |
| `travel-feiyu/mod/fun.travel/host/factory.py` | 2 / 2 | 将上述手账实现及资源同步到独立端 |
| `travel-feiyu/mod/fun.travel/host/panel.py` | 279 / 245 | 将上述手账实现及资源同步到独立端 |
| `travel-feiyu/mod/fun.travel/host/room_canvas.py` | 5 / 1 | 将上述手账实现及资源同步到独立端 |
| `travel-feiyu/mod/fun.travel/host/runtime.py` | 2 / 2 | 将上述手账实现及资源同步到独立端 |
| `travel-feiyu/mod/fun.travel/host/settings_page.py` | 6 / 6 | 将上述手账实现及资源同步到独立端 |
| `travel-feiyu/mod/fun.travel/host/store.py` | 1 / 1 | 将上述手账实现及资源同步到独立端 |
| `travel-feiyu/mod/fun.travel/mod.json` | 3 / 3 | 将上述手账实现及资源同步到独立端 |
| `travel-feiyu/mod/fun.travel/resources/data/travel_catalog.json` | 26 / 13 | 将上述手账实现及资源同步到独立端 |
| `travel-feiyu/mod/fun.travel/resources/images/market/awning.webp` | - / - | 将上述手账实现及资源同步到独立端 |
| `travel-feiyu/mod/fun.travel/resources/images/market/big_orange.webp` | - / - | 将上述手账实现及资源同步到独立端 |
| `travel-feiyu/mod/fun.travel/resources/images/market/brass_astrolabe.webp` | - / - | 将上述手账实现及资源同步到独立端 |
| `travel-feiyu/mod/fun.travel/resources/images/market/caramel_waffle.webp` | - / - | 将上述手账实现及资源同步到独立端 |
| `travel-feiyu/mod/fun.travel/resources/images/market/clover_bookmark.webp` | - / - | 将上述手账实现及资源同步到独立端 |
| `travel-feiyu/mod/fun.travel/resources/images/market/fish_biscuits.webp` | - / - | 将上述手账实现及资源同步到独立端 |
| `travel-feiyu/mod/fun.travel/resources/images/market/golden_four_leaf.webp` | - / - | 将上述手账实现及资源同步到独立端 |
| `travel-feiyu/mod/fun.travel/resources/images/market/longjing_melon_seeds.webp` | - / - | 将上述手账实现及资源同步到独立端 |
| `travel-feiyu/mod/fun.travel/resources/images/market/mini_polaroid.webp` | - / - | 将上述手账实现及资源同步到独立端 |
| `travel-feiyu/mod/fun.travel/resources/images/market/pack.webp` | - / - | 将上述手账实现及资源同步到独立端 |
| `travel-feiyu/mod/fun.travel/resources/images/market/shelf.webp` | - / - | 将上述手账实现及资源同步到独立端 |
| `travel-feiyu/mod/fun.travel/resources/images/market/snow_candy.webp` | - / - | 将上述手账实现及资源同步到独立端 |
| `travel-feiyu/mod/fun.travel/resources/images/market/ticket_anecdote.webp` | - / - | 将上述手账实现及资源同步到独立端 |
| `travel-feiyu/mod/fun.travel/resources/images/market/ticket_party.webp` | - / - | 将上述手账实现及资源同步到独立端 |
| `travel-feiyu/mod/fun.travel/resources/images/market/ticket_visit.webp` | - / - | 将上述手账实现及资源同步到独立端 |
| `travel-feiyu/mod/fun.travel/resources/images/market/ticket_witness.webp` | - / - | 将上述手账实现及资源同步到独立端 |

</details>

## 三、性能分析

Windows 11 x64、Python 3.12、PySide6。仓库根使用 `PYTHONPATH=.`、`QT_QPA_PLATFORM=windows` 运行 `.venv/Scripts/python .scratch/travel220/visual.py`。真实素材、图标预热后两个界面各 150 次刷新，行囊中位 0.0734 ms、P95 0.0826 ms，货架中位 0.0380 ms、P95 0.0473 ms。统计控件更新，不含系统合成。原生 Bongo 执行 `lite/verify_wardrobe.py`，独立版和扩展各换装 29 次，均值分别 13.47 ms、13.35 ms，最大 21.59 ms、16.67 ms。

- 小屋保留可见时 15 fps 计时，翻转判断每次绘制一次。背包与商店在选择、购入及手账刷新时更新，没有新增后台计时器或工作线程。
- 新图额外占 220404 字节。桌面每个窗口常驻两组物品按钮与分区货架，按商品数量增长，图标按路径复用。112×112 的 32 位单图约 49 KiB，首次访问从本地读图。未测长时间内存走势。
- 新 UI 沿用已有本地存档和购买流程，没有额外联网、系统接口或每帧写盘。打包若本地缺 Bongo 发行包才从 GitHub 下载，安装时从 Setup 离线解包。

## 四、实机运行记录

- 旧版针对更名、设置入口、小屋和安装选项的测试为 4 failed、12 passed。最终 `python -m pytest -q tests/test_petcore_travel_mod.py tests/test_petcore_candidate_packaging.py` 三轮均为 26 passed。`ruff check pet/ petcore/ tests/ examples/petcore-mods/fun.travel` 通过。
- `python .scratch/travel220/suite.py` 分批执行 645 个文件，12216 passed、24 skipped、6 failed。旧打包样本的 4 个 WebView 断言、旧脚本 BOM 和文档品牌检查与前一版一致。未单独做满载压力测试。
- `python -X utf8 lite/build.py` 构建的两个 Bongo ZIP 与上次验收包字节一致。九套服饰、128 张表情和两种键鼠模式回归通过。独立版及扩展均实测 306×189、612×378、1224×756，重启恢复冬装紫眼和双手键盘。
- `travel-feiyu/desktop/build_exe.ps1 -Version 2.2.0` 构建独立版，`TravelFeiyu.exe --smoke-check` 在隔离存档下退出 0。桌宠 `scripts/build_petcore.ps1 -Clean -Installer -OutputRoot artifacts/travel-2.2.0/setup` 使用本机开发证书，`strict=True`、签名 Valid。最终安装向导截到两项可选任务，未实际覆盖用户安装。使用安装脚本的同一组任务、文件条目和版本判断构建隔离测试安装器，不选、分别单选、全选和高版本保护共 5 组通过。
- 移动端 TypeScript 检查、Vite 打包和 `node --test tests/engine.test.mjs` 均通过。Chrome 390×844 视口验证装松饼、取下护符、购买 45 草车票、返回并装包。GitHub Actions 构建 `50506930328` 成功。APK 保留 `com.merzlin.travelfeiyu`，版本码 220，版本 2.2.0。`apksigner verify` 的 v1/v2/v3 均通过。改用本地固定签名，旧调试签名可能要求卸载。`adb devices` 为空，未验证安卓实体设备覆盖安装。
- 依次用 1.6.0 和 2.1.0 模拟已安装记录，桌宠解析 18 项清单，四个新版条目全部返回 `update-available`。主机网络后续解析 GitHub API 至回环，改用远端 Actions 回下载 5 份资产，逐包核对 SHA-256、ZIP CRC，更新 `packs-v1` 后重新下载逐字节比较。`git ls-remote --tags` 确认仅在校验通过后创建的 `dlc-travel-2.2.0-bongo-1.9.4` 指向 `b41a81c`。

本地产物在 `artifacts/travel-2.2.0/`，包括安装器、两页对照图、方向演示及手机截图。`evidence/SHA256SUMS.txt` 保存各安装包摘要。
