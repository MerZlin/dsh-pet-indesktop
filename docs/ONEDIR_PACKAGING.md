---
AIGC:
    Label: "1"
    ContentProducer: 001191440300708461136T1XGW3
    ProduceID: e1503192c50cbf4a9392ca071882b90f_d44cd8a3b12211f18039525400461939
    ReservedCode1: 5WS8ZIlf31sY8kOZGi3OuLj7wtTR4orlRD+uQa4vpN/zbG9icu3IcPiWHfrwX3FNAnkDwfOlDoaC6pO5on6QU9u6BhQY8Zvk9FgkMQ7xBy5xT9qvgmVNFq1i/Rd205JLy3QoCQjQoilIbKr0n59e8Zxm5NeUzvEkLeDmjfwJRUMj8DxzCVnfPdOP0Hs=
    ContentPropagator: 001191440300708461136T1XGW3
    PropagateID: e1503192c50cbf4a9392ca071882b90f_d44cd8a3b12211f18039525400461939
    ReservedCode2: 5WS8ZIlf31sY8kOZGi3OuLj7wtTR4orlRD+uQa4vpN/zbG9icu3IcPiWHfrwX3FNAnkDwfOlDoaC6pO5on6QU9u6BhQY8Zvk9FgkMQ7xBy5xT9qvgmVNFq1i/Rd205JLy3QoCQjQoilIbKr0n59e8Zxm5NeUzvEkLeDmjfwJRUMj8DxzCVnfPdOP0Hs=
---

# onedir 打包流水线（绿色版 zip + Inno Setup 安装包）

petcore 的 Linux/macOS 候选构建使用独立入口，见 [PETCORE-POSIX](PETCORE-POSIX.md)；
本页旧版发布流程不因此切换。目标平台原生验收状态见该文档与关联交付报告。

Android 原生测试包使用独立 Gradle 工程，共用角色素材；其工具链、资源导出和
验收见 [Android 悬浮桌宠](ANDROID.md)，不使用下述 PyInstaller 流程。

目标：**运行期零解压**——不再产生 `C:\...\Temp\_MEIxxxxxx` 缓存。

- onefile：每次启动把全部素材解压到系统临时目录；崩溃/强杀/断电残留；启动慢（GIF 版 800MB 每次全解压）
- onedir：直接从安装目录加载，任何盘都不产生 `_MEI`，启动快，卸载即净

## 一、构建 onedir + zip 绿色版

应用图标由待机封面帧生成（`python scripts/make_icon.py` → `assets/icon.ico`），
exe、运行期窗口图标与安装包共用同一份；换形象后重新生成即可（见下面
[运行期应用图标](#运行期应用图标assetsiconico三端都带)）。

```powershell
# 全部变体：
#   webm-chat（默认）| webm | gif-chat | gif（GIF 变体加 -Gif 先生成 GIF 素材）
powershell -ExecutionPolicy Bypass -File scripts\build_onedir.ps1 -Variant webm-chat
```

产物：

```
dist-onedir\dsh-pet-standalone-webm-chat\          ← onedir 目录（绿色版 = 整个文件夹）
dist-onedir\dsh-pet-standalone-webm-chat-portable.zip
```

绿色版用法：解压 zip 到任意盘（E:\、D:\、U 盘均可），双击 exe 即用；无安装、无缓存。

### 语音依赖门禁（4.3.1）

4.3.1 的语音依赖门禁在三端构建中均强制执行：构建前运行
`python scripts/verify_bundle_tts.py --environment`，要求已安装的 edge-tts 满足
`requirements.txt` 的 `>=7.3.1,<8`；冻结后运行同脚本的 `--app-dir` 检查，
同时核对模块闭包、包内发行元数据和构建环境版本。旧版本、缺元数据或版本不一致
均中止打包。环境依赖可用 `python -m pip install -r requirements.txt` 更新。
不能只在系统 Python 升级：必须用实际运行 PyInstaller 的解释器安装和检查。
协议变更的旧版 403 对照及真实试听证据见
[4.3.1 交付报告](PR-REPORT-DESKTOP-431-2026-10-16.md)。
**`--app-dir` 那一份清单从 2026-10-17 起还要求 `keyring`**（收费后端的凭据存储，
四个变体都要有；理由见下方第四节「`keyring` 四个变体都带」）。

### 包体瘦身（默认开启，`-SkipSlim` 可关闭）

构建在 Qt runtime 复制之后、中文编码自检之前自动执行 `python scripts\slim_bundle.py`：

- **移除白名单**：Qt Quick/QML 栈（`Qt6Quick` / `Qt6Qml*`）、`Qt6VirtualKeyboard` + 平台输入法插件、`Qt6OpenGL`、`opengl32sw.dll`、非中英 `*.qm` 翻译（保留 12 个中英）、PIL `_avif` 扩展、OpenCV 的 FFMPEG 视频后端（`_internal/cv2/opencv_videoio_ffmpeg*.dll`，本机实测 28 MB —— 本地 OCR 只用 cv2 的图像算子，不碰视频 I/O；删掉后冻结包 OCR 实测照常认出文字，见下文「随包的本地 OCR 模型」）—— 合计 125 文件 / 81 MB；
  **QtPdf 不在白名单里**（2026-10-31 修订）：聊天附件读 PDF 走 `PySide6.QtPdf`
  （`pet/chat/pdf_document.py` 的 `QPdfDocument`），`Qt6Pdf.dll` / `QtPdf.pyd` /
  `plugins/imageformats/qpdf.dll` 都是运行时文件。旧条目写于 PDF 功能之前，会让默认
  构建撞上自己的依赖闭包校验（`QtPdf.pyd` 仍 import `qt6pdf.dll`，exit=5）。详见
  [PR-REPORT-4.5-BUILD-SLIM-2026-10-31.md](PR-REPORT-4.5-BUILD-SLIM-2026-10-31.md)；
- **安全校验**：移除前做依赖闭包校验（pefile 反向 import 检测，保留的二进制若仍引用待删文件即中止）与必需清单校验（核心运行文件齐全），任一失败即中止构建；
- **效果**：onedir 目录 309 MB → 256 MB，portable zip 176.2 MB → 146.5 MB（−12.8%）；
  **注意口径**：上表与这组数字都是 **2026-09 的实测**（当时的包体还没有本地 OCR 的
  numpy / cv2 依赖）。本地 OCR 把它们带回包之后，产品变体**没有重测过**体积；
  手边有实测数字的是 OCR 探针包（2026-10-13，`--console` 最小依赖，不是产品变体）：
  `du -sm` 334 MB，删掉那一个 OpenCV 视频后端（28 MB）后 306 MB，移除清单命中
  100 项、违例 0（证据：`.scratch/screen-capture/build_ocr_hidden.out`）。
  产品变体下次出包时应该顺手量一遍并回填这里，而不是继续引用 2026-09 的数字；
- 后续需要完整 Qt 栈（例如启用 QML 界面）时加 `-SkipSlim`；
- 冒烟建议：把配置切到 `voice_chime_schedule=every_minute` 启动 exe，确认 `%APPDATA%\dsh-pet-standalone-<variant>\voice_chime_cache` 新增 mp3（edge-tts 合成落盘），验证完恢复配置。

### 内置素材只带 core 闭包（2026-10-22 定的发布形态，2026-10-31 落到构建脚本里）

发布包里的内置角色素材**只有 core 闭包五类**：`idle` / `move` / `turn` / `click` /
`drag`（共 11 段）。`events` / `random` 属**素材包**内容，用户按需下载，不随安装包走。

CI 三端一直在 PyInstaller **之前**删源码树里的这四个目录（`build-*.yml` 的
"Slim bundled assets to core closure"）；本机构建以前没有这一步，而
`--add-data` 对 `assets/characters` 是**整树**拷贝 ⇒ 开发机那份完整素材树原样进了
payload。2026-10-31 实测（`dist-onedir/dsh-pet-standalone-webm-chat`）：

| 目录 | 文件数 | 字节 |
|---|---:|---:|
| `videos/events`（含 `balance`） | 6 | 2,733,107 |
| `videos/random` | 89 | 46,191,352 |
| `frameseq/events` | 1,452 | 82,604,458 |
| `frameseq/random` | 21,415 | 1,257,919,574 |
| **合计（不该随包）** | **22,962** | **1,389,448,491** |

后果不只是包大：`scripts/verify_installer.ps1` 的严格口径（"发行包不得夹带开发机
素材"）必然判红，本机打出来的包只能加 `-AllowDevAssets` 验收 —— 也就是永远过不了
发布口。

`scripts/build_onedir.ps1` 现在默认裁掉它们，并且**裁的是产物**而不是源码树
（`_internal\assets\characters\<角色>\{videos,frameseq}\{events,random}`）：

- Windows onedir 在入口拒绝 `-SkipBuild`，避免给旧 payload 写入当前源码树的源清单；
- 开发机的完整素材树不被一次构建毁掉（`frameseq` 清空后要重转 106 段，冷缓存约 28 min）；
- **幂等**：目录不存在就跳过（GIF 变体打的是 `assets/characters_gif`，没有这一层），
  重复跑不报错；
- 删完立刻对产物验 core 闭包五类：**少一类就中止构建**。少一整类动作不会让界面报错，
  只表现为"点了没反应"，只能在这一步拦；
- 要全量素材做本地实验时加 `-KeepDevAssets`；这样的包**过不了**上面那条严格口径
  （`-AllowDevAssets` 只把事情降级成告警），本来就是给本机调试用的。

守卫：`tests/test_installer_variants.py`（契约 8，把那段代码抽出来在假 bundle 上真跑：
删对、幂等、core 缺一类必须非零退出、没有 `characters` 树的变体跳过、位置在
`-SkipBuild` 之外且在打 zip/编译安装包之前）与 `tests/test_ci_workflows.py`
（三端 CI 的裁剪类目必须与脚本的类目表逐项一致，防两处各自漂移）。

### 运行期应用图标：`assets/icon.ico`（三端都带）

macOS 的正式构建在最终签名前写入 `LSUIElement=true`：独立设置进程从启动起
作为 Accessory 运行，避免先登记成 Dock 最近应用再隐藏。主进程仍按
`show_dock_icon` 显式切换 Regular / Accessory；这不是取消用户的 Dock 显示设置。
实机记录见 [macOS 多屏与 Dock 修复报告](PR-REPORT-MACOS-DESKTOP-2026-10-21.md)。

`--icon assets/icon.ico`（Windows）/ `--icon assets/icon.icns`（macOS）只决定
**可执行文件 / `.app` 的图标资源**；窗口标题栏那一个图标是运行期由
`pet/application_icon.py::load_application_icon()` 从 `<_MEIPASS>/assets/icon.ico`
读出来的（源码运行时取仓库根的同一相对路径）。所以这一份本身**也必须进包**，
三个构建脚本各有一行：

| 脚本 | 那一行 |
|---|---|
| `scripts/build_onedir.ps1` | `--add-data "assets\icon.ico;assets"` |
| `scripts/build_macos.sh` | `--add-data "assets/icon.ico:assets"` |
| `scripts/build_linux.sh` | `--add-data "assets/icon.ico:assets"` |

- **为什么 `--icon` 不算数**：它写的是**文件图标**，冻结进程里窗口图标读的是
  `_MEIPASS` 布局；而**漏掉这一行不会有任何构建报错**——包照出、图标静默没有。
  （反过来，源文件**不存在**时 PyInstaller 会直接报 `Unable to find '<源>'` 并中止
  构建：本机实测 6.22.2，文件源与目录源都是这个行为。所以这里不需要再加一道存在性
  门，要守的是"这一行在不在、指向对不对"。）
- **真机实测的落点**：`--add-data "assets/icon.ico;assets"` 在冻结进程里就是
  `<_MEIPASS>/assets/icon.ico`（onedir 的 `_MEIPASS` = 安装目录里的 `_internal`；
  本机用只带这一行的最小 onedir 探针包实测：产物 `_internal/assets/icon.ico`
  419 110 字节，冻结进程里 `is_file()` 为真）。
- **macOS 上它同样在 `_MEIPASS` 里看得见（源码级推断，未在 Mac 上跑）**：
  PyInstaller 6 把**数据**目录放 `Contents/Resources`，再把整个目录交叉链接（符号
  链接）回 `Contents/Frameworks`，而 `sys._MEIPASS` 就是 `Contents/Frameworks`
  ——两条规则写在同一段源码注释里（`PyInstaller/building/osx.py`，本机装的是
  6.22.2）。`verify_rapidocr_models.py` 找产物时同时试
  `Contents/Resources/<rel>` 与 `Contents/Frameworks/<rel>`，正是同一机制的既有证据。
  Linux 无此层，`_MEIPASS` 就是产物根。
- **Linux 上更要靠它**：PyInstaller 在 Linux 忽略 `--icon`（见 `build-linux.yml`
  的说明），窗口/任务栏图标只能来自这条 `--add-data`。
- **图标本体是构建期生成的**：`scripts/make_icon.py` 从待机封面帧出
  `assets/icon.ico`（Windows 构建第 [0/3] 步；macOS 另跑 `--icns` 出 `.icns`；
  Linux 不重生成，随包用的就是入库的那一份）。入库的是**多尺寸** ICO（实测 10 档：
  256/128/96/64/48/40/32/24/20/16，419 110 字节），只为保证干净克隆与 CI 能构建
  （`.gitignore` 里是白名单）。
- **安装包不用额外条目**：`packaging/dsh-pet.iss` 的 `[Files]` 递归拷整个 onedir
  目录，`SetupIconFile` 另用同一份 ICO 作安装包图标。
- **契约测试**：`tests/test_application_icon.py` 钉住三件事——三端脚本里的
  `--add-data` 真的挂在 PyInstaller 调用上、目标目录等于产品常量
  `pet/application_icon.py::APPLICATION_ICON_RELATIVE_PATH`（`("assets", "icon.ico")`，
  唯一真相源，脚本里不抄第二份路径）、多尺寸与生成器 `make_icon.ICON_SIZES` 一致；
  顺带钉住"没有 Qt GUI 应用时不许构造 QIcon"（真实崩溃形态：无应用时
  `QIcon(<文件>)` 让进程以退出码 127 死掉，空的 `QIcon()` 无碍）与
  "缺件/坏件只回退成空图标、不抛异常"。

### 随包分发的第三方二进制：`resources/presentmon/`

游戏帧率段（灵动岛 `fps`）的读数是桌宠**起一个独立子进程**跑官方 PresentMon 拿到的，
程序本体随 Windows 包分发：

| 文件 | 说明 |
|---|---|
| `resources/presentmon/PresentMon-2.6.0-x64.exe` | 上游 v2.6.0 release 的独立控制台程序（x86-64），sha256 `b2a706bc…f1af`，980320 字节 |
| `resources/presentmon/LICENSE.txt` | 同一 release 源码树里的 MIT 许可原文（逐字节相同），随二进制一起进包 |

- **只 Windows**。4.5 在 `scripts/build_onedir.ps1` 加入资源，四个 Windows 变体
  （webm / webm-chat / gif / gif-chat）都带；`scripts/build_linux.sh` 与
  `scripts/build_macos.sh` 不加载也不捆它（`tests/test_presentmon_packaging.py` 钉住）。
  非 Windows 平台上 `pet/island/game_fps.py` 整段按「不支持」呈现。
- **架构只有 x86-64**：上游 release 里 x64 与 ARM64 是两个资产，产品只支持 x64，
  构建门会校验 PE 头里的机器类型（ARM64 二进制混进来即中止）。没有也不要有 arm64 变体。
  **运行期也判架构**（`game_fps.platform_problem`：读 `PROCESSOR_ARCHITECTURE` /
  `PROCESSOR_ARCHITEW6432`，ARM64 与其它架构按 `unsupported` 降级并说明「ARM64 未验证」）
  ——构建期那道门只管"包里是哪个二进制"，管不了"跑在什么机器上"。
- **4.5 的两道门**。`scripts/build_onedir.ps1` 遇到任一非零退出码就中止构建。
  1. PyInstaller **之前**：`python scripts\verify_presentmon.py` 校验源目录里的文件；
  2. **产物里**：`python scripts\verify_presentmon.py --path <app>\_internal\resources\presentmon\<exe>`
     再验一次——`--add-data` 在源目录缺失时一个错都不报，产物会静默少一个后端，而
     界面看不出来（那一段只按「缺少内置采集程序」呈现，功能永远不出数）。
  判据只有一份，来自 `pet/island/game_fps.py` 的 `BACKEND_EXE_NAME` / `REQUIRED_SHA256`；
  本目录、构建脚本与验证脚本都不再写第二份字面量。
- **5.0 的两道门**。`scripts/build_petcore.ps1` 在转帧前、打包后签名前分别运行
  `python -m scripts.verify_petcore_presentmon <根目录>`。先传仓库根，再传目录包的 `_internal`。
  文件名、相对目录和摘要来自 `petcore/platform/fps.py`，只复用通用的文件校验逻辑。
  任一文件缺失、名称或摘要错误、架构不符都会中止。校验不启动采集程序。
- **升级 PresentMon**。替换共享 exe 后同步改 `pet/island/game_fps.py` 与 `petcore/platform/fps.py` 的 `BACKEND_EXE_NAME` /
  `REQUIRED_SHA256` / `SOURCE_TEXT`、本节的表格与 `THIRD_PARTY_NOTICES.md` 第 6 节。
  文件名自带版本号，就是为了不让「同名不同版」成为静默替换。
- **手工取得（换机 / 升级时）**：`curl -L -o resources/presentmon/PresentMon-2.6.0-x64.exe <release 资产 URL>`，
  然后 `python scripts/verify_presentmon.py` 自证；许可文本从同一 release 的源码树取
  `LICENSE.txt`。构建过程本身**不联网**：仓库带二进制，CI 与干净克隆才能离线复现，
  这也是本仓库对「构建必需二进制」的既有处置方式（同 `assets/icon.ico`）。

### 随包分发的 Rust Harness：`_internal/bin/pet-harness.exe`（2026-11-11, R6）

助手的引擎是 Rust 的 `pet-harness` 可执行文件。`pet/harness_client/locate.py` 的搜索顺序
是**「打包形态 → 开发树 → PATH」**：开发机的 `target/release` 永远在，所以一个**没随包**
的包在本机也"能用"，到用户机器才表现为「引擎不可用」——源码测试全绿、启动冒烟也看不到。
这一节说明为什么产物里必须有一份，以及凭什么证明"这一份就是构建出来的那一份"。

| 产物里的文件 | 说明 |
|---|---|
| `_internal/bin/pet-harness.exe` | release 二进制，Windows 上按 `+crt-static` 构建 |
| `_internal/bin/pet-harness.manifest.json` | 版本 / target / sha256 / 大小 / 源码事实（`Cargo.lock` 摘要、rustc 版本、提交）/ 导入表 / crate 与许可清单 |
| `_internal/bin/pet-harness.NOTICE.md` | 第三方声明：参与 release 构建的每个 crate 的版本与许可表达式（build 期辅助 crate 保守计入） |
| `_internal/bin/pet-harness.LICENSES.txt` | 第三方许可**全文**（从各 crate 源码目录取，去重，约 390 KB） |
| `_internal/bin/pet-harness.verify.json` | 打包脚本的校验回执（哈希、自述、导入表、隔离环境证据、doctor 结果） |

- **一份实现，三端共用**：`scripts/build_harness_bundle.py`。三个构建脚本都只调它
  （`stage` 构建+过门+写暂存；产物阶段用 `stage --no-build --app-dir` 落点+再验），
  落点/清单/许可文件名全部来自 `pet/harness_client/locate.py` 的常量，脚本里没有第二份字面量。
- **为什么 `+crt-static`**：`_internal\bin\` **不是** DLL 搜索目录，动态 CRT
  （`VCRUNTIME140.dll` / `ucrtbase` / `api-ms-win-crt-*`）在这里就是要用户在装 VC++
  运行库才跑得起来，而静默失败的形态是"引擎起不来"。静态 CRT 的实测导入表只有
  `ADVAPI32/KERNEL32/WS2_32/bcrypt/bcryptprimitives/ntdll` 与
  `api-ms-win-core-synch-l1-2-0`（2026-11-11 实测，记录在清单的 `dynamicImports`）。
- **三道门**（任一不过即中止构建）：
  1. **自述一致**：`pet-harness version` 的 `version`/`target` 必须等于清单里的值
     ——"拿了一个旧的 `target/release` 去打包"因此变成构建期失败，而不是用户机器上的
     协议不匹配。`doctor` 的 JSON 也带同一对字段（`harnessVersion` / `target`）。
  2. **动态依赖**：读二进制导入表（PE `.idata` / ELF `DT_NEEDED` / Mach-O `LC_LOAD_DYLIB`），
     只允许系统库；Windows 上额外拒绝动态 CRT。
  3. **隔离冒烟**：把 PATH 里所有含 `cargo`/`rustc` 的目录剔掉、删掉 `CARGO_HOME`/
     `RUSTUP_HOME` 等变量，再跑 `version` 与 `doctor --root <临时目录>`——「不依赖系统
     Rust/Cargo」是被执行过的，不是被声明的。
- **两道落点**：PyInstaller 之前 `stage` 写暂存目录，参数里带
  `--add-data "$harnessStaging;bin"`；**产物里**再由 `stage --no-build --app-dir` 独立落一次
  并校验。产物校验能发现暂存目录通过后、实际打包过程引入的缺失。macOS 的落点刻意排在 `codesign` 之前
  （签名后改 `.app` 内容会让签名失效）。
- **运行期校验**：`locate.verify_packaged_binary()` 用清单里的 sha256 比对产物里的那一份，
  不一致抛 `HarnessBinaryMismatch`（被换过/清单过期要让人看见，不降级）。它不在每次
  `locate_pet_harness()` 上跑——诊断与验收显式调用。
- **升级 harness**：换版本只需重建 harness 工作树；清单与许可在构建期重新生成，
  不需要手改仓库里任何字面量。`docs/PACKAGING.md`（harness 仓库）是发布二进制契约。
- **本批证据边界**：Windows 上真实构建并验过；Linux/macOS 的接线、门禁代码路径与许可
  生成是同一份实现，但**没有在本机跑过**，不冒充平台覆盖。

### 随包的本地 OCR 模型：`resources/rapidocr_models/`

「截图提取文字」（快速识屏）走**随包**的三个 ONNX 模型，加载路径上没有任何下载分支：

| 文件 | 说明 |
|---|---|
| `resources/rapidocr_models/PP-OCRv6_det_small.onnx` | 文本检测（9.5 MiB），sha256 `090f04ab…f94f` |
| `resources/rapidocr_models/PP-OCRv6_rec_small.onnx` | 文本识别（20.2 MiB），sha256 `6f327246…4884` |
| `resources/rapidocr_models/ch_ppocr_mobile_v2.0_cls_mobile.onnx` | 方向分类（0.6 MiB），sha256 `e47acedf…215c` |
| `resources/rapidocr_models/LICENSE.txt`、`MODEL_LICENSES.md` | 上游 Apache-2.0 全文与模型许可/出处声明（逐字节拷贝，随模型进包） |
| `resources/rapidocr_models/NOTICE.md` | 本目录的出处与许可说明（本项目编写） |

三个 ONNX 合计 **30.3 MiB / 31.7 MB**（31 749 509 字节，2026-10-13 实测；
`du -sm` 报 31 MB），加上许可证与说明三份文本共 22 659 字节。

- **三端都带**：`--add-data "resources/rapidocr_models;…"` 写在三个构建脚本里
  （`build_onedir.ps1` / `build_linux.sh` / `build_macos.sh`），四个变体都有。
- **引擎模块本身还要 hidden-import**（2026-10-13 交叉审查 B1）：截图的引擎走的是
  **动态 seam**——`pet/screen_capture/actions.py::_resolve_engine` 用 `importlib` 按
  字符串（`OCR_MODULE = "ocr"`）解析 `pet.screen_capture.ocr`，仓库 `pet/` 下没有一处
  静态 import 指向它，PyInstaller 的静态分析从入口摸不到。少了这条参数，模型与配置
  都在包里、**引擎模块不在**：冻结包里解析不出引擎，产品不崩，只是右键
  「截图 → 提取文字」永远置灰（本机实测：不带那条参数的包 `ocr_engine_available()`
  为假，带上的包认出字，见 `.scratch/screen-capture/build_ocr_hidden.out`）。
  三个构建脚本因此都带 `--hidden-import pet.screen_capture.ocr`
  （守卫：`tests/test_screen_capture_packaging.py`）。
  **它还决定整条依赖链在不在包里**：`rapidocr` / `cv2` / `numpy` / `onnxruntime` 都是
  靠 `ocr.py` 的静态 import 才进图的。OCR 探针包实测：不带的产物 200 MB（本地 OCR
  整条链都不在，却还扛着 31 MB 用不上的模型），带上的 334 MB——**这条 hidden-import
  是本地 OCR 在冻结包里是否存在的那一个开关**；本地 OCR 在包里的边际体积 ≈ 134 MB
  （含 31 MB 模型；探针包口径，非产品变体）。
- **运行期按字符串解析的模块（"动态导入目标"）也必须 hidden-import**，清单**三端只有一份**
  （`scripts/dynamic_hidden_imports.py`，2026-11-01 起）：两个来源——
  ① `pet/assistant/panel.py` 用 `heavy_imports.lazy_module("pet.assistant.X")` 推迟的
  15 个模块（含 `jobs` / `jobs_ui`——只在打开「任务记录」页时才用到）；
  ② PEP 562 `__getattr__` 表（`pet/context_menus/__init__.py` 的 `.modern`、
  `pet/chat/__init__.py` 的 `.models` / `.service`）。PyInstaller 的静态分析看不到这些
  字符串：**`pet.context_menus.modern` 缺了是启动即崩**（主窗构造
  `from .context_menus import build_modern_menu` 一执行就走到它），助手那批则是
  "源码全绿、启动 smoke 也绿，冻结包第一次打开那一页才 `ModuleNotFoundError`"。
  归属规则只有一条：`pet.chat` / `pet.assistant` 在 no-chat 变体里被
  `--exclude-module` 整包排除，所以落在这两个包里的目标只给 chat 变体
  （`context_menus.modern` 四个变体都带）。
  **2026-11-01 Astra 发布阻塞的根因就是"只有 Windows 带了这份清单"**：
  `build_onedir.ps1` 重新手写了一份 `$lazySeamHidden`，而 `build_linux.sh` /
  `build_macos.sh` 一条都没带，这两端打出来的包一启动就崩。现在三个脚本都只从单源取
  参数（`--variant <名字>` 输出 `--hidden-import` 序列；未知变体直接报错），脚本里
  **不许**再出现第二份模块名。构建前的 `--check` 是 fail-closed 的那一半：源码里新增
  惰性目标却忘了登记，构建当场中止。机器守卫是 `tests/test_onedir_lazy_imports.py`：
  它用**独立**的第二次扫描对账（产品侧扫描器退化也会红），并**静态模拟冻结包**
  （入口的静态可达模块 ∪ 该变体的 hidden-import）逐个变体判"缺不缺模块"——补齐之前
  它对 Linux/macOS 是红的，正是那起事故的形状。产物侧的模块图门目前只有 OCR 那一对
  （`verify_rapidocr_models.py --app-dir`），动态清单没有产物侧门，所以只能靠这条静态
  模拟 + 构建期 `--check`。
- **还要带 rapidocr 的两份配置数据**：`config.yaml` / `default_models.yaml` 从已装的
  `rapidocr` 包里显式取（构建脚本用 `python -c "import rapidocr; …"` 解析包目录），
  落点 `_internal/rapidocr/`（macOS 的 `.app` 按 bundle 规范落在 `Contents/Resources/`
  下同名路径——产物侧的门按"存在性"找这两处，不按平台猜）。不这么做的话冻结包里引擎
  连构造都失败（2026-10-13 实测）；
  而用 `--collect-data rapidocr` 会把它 wheel 自带的同一批 30.3 MiB 模型**再收一份**，
  所以只补这两份 yaml。
- **判据只有一份，来自 `pet/screen_capture/ocr.py`**（`MODEL_FILES` / `MODEL_SHA256` /
  `MODEL_RELATIVE_DIR`）**与 `actions.py` 的 seam**（`OCR_MODULE`，脚本用
  `required_bundle_modules()` 现算，不抄第二份字面量）。缺件或换版不会让程序崩，
  只会让识别静默变差（错字/漏行）或直接报「请重新安装」，所以必须在打包阶段拦住。
- **两道门 × 三端的实际接线**（`scripts/verify_rapidocr_models.py`）：
  1. **构建前**：`python scripts/verify_rapidocr_models.py` 校验源目录里的三个模型
     （三端都有，排在 PyInstaller 之前）；
  2. **产物里**：`python scripts/verify_rapidocr_models.py --app-dir <产物根>` 从**产物**
     里判三件事——引擎模块在不在产物的模块图里（读内嵌 PYZ 的 TOC，读不出来即判失败）、
     模型在不在且 sha256 对不对、rapidocr 的两份配置在不在。三端脚本都调了它
     （Windows 在 `build_onedir.ps1`，Linux/macOS 在各自 shell 脚本里）。
  **真机跑过的只有 Windows**：`--app-dir` 在 Windows 上实测过（正例与反例都跑过，
  见 `.scratch/screen-capture/build_ocr_hidden.out`）；Linux/macOS 那一行是按同一份
  实现接的线，**从未在本机构建或运行过**（本机是 Windows），别把它当作已验证。
- **`numpy` / `cv2` 不再是「构建机环境污染」**：本地 OCR 直接 import numpy、rapidocr
  直接 import cv2，两者都是随包依赖（`requirements.txt` 已声明）。构建脚本的
  `--exclude-module` 与 `slim_bundle.py` 的 `FORBIDDEN_GLOBS` 里的 numpy 条目都已删除
  ——留着会让**每一次**构建红在一个完全正常的产物上；而排除它们曾让冻结包的 OCR
  全线不可用（2026-10-13 实测，v3 变体）。
- **升级模型**：换文件后同时改 `pet/screen_capture/ocr.py` 的 `MODEL_FILES` /
  `MODEL_SHA256`、本节的表格与 `THIRD_PARTY_NOTICES.md` 第 7 节。文件名自带版本号
  （`PP-OCRv6_*`）就是为了不让「同名不同版」成为静默替换。

### 随包的许可与声明：`LICENSE` + `THIRD_PARTY_NOTICES.md`（2026-10-17）

三个构建脚本各加两行 `--add-data`（`build_onedir.ps1` 是 `"LICENSE;."` 与
`"THIRD_PARTY_NOTICES.md;."`，两个 shell 脚本用 `:` 分隔），落在**包的数据根**——
onedir 里就是 `_internal/`，安装包整目录拷贝即随分发：

| 文件 | 为什么必须随包 |
|---|---|
| `LICENSE` | 项目自身的 MIT 许可全文 |
| `THIRD_PARTY_NOTICES.md` | 第 1 节是内置点击音（`assets/sounds/duck/Ya1.mp3` / `Ya2.mp3`，MeteorNOX）的**完整 MIT 正文**；其余各节是角色素材署名限制、PresentMon / OCR 模型 / lunar-python 等随包第三方组件的许可与来源 |

- **为什么不能只靠源码仓库**：`assets/sounds` 一直在打（`--add-data "assets\sounds;assets\sounds"`），
  而许可正文只在仓根那份文档里。产物是独立分发的复制件，MIT 要求许可正文随复制件一起走，
  「见源码仓库的 THIRD_PARTY_NOTICES.md」对拿到 zip / 安装包 / APK 的用户不成立。
- **漏了不报错**：`--add-data` 在源文件存在时静默拷贝，删掉这两行不会有任何构建错误，
  只是产物里少两份声明（同 `assets/icon.ico` 那类失败模式）。守卫是
  [`tests/test_packaging_keyring_notices.py`](../tests/test_packaging_keyring_notices.py)：
  三端脚本里那两行必须真的挂在 `--add-data` 上、目标目录是本节的 `.`。
- **本机实测的落点**：`_internal/LICENSE` 与 `_internal/THIRD_PARTY_NOTICES.md`
  （`_MEIPASS` 指向 `_internal`，探针源码 `probe_frozen.py` 与原始输出见
  `.scratch/packaging-final-20261017/evidence.txt`；最小探针，不是产品变体）。
- **Android 侧同一件事**：`scripts/export_android_assets.py::copy_notices` 把
  `android/NOTICE.txt`、`android/LICENSE-APACHE-2.0.txt` 与仓根
  `THIRD_PARTY_NOTICES.md` 一起拷进 APK 资产根（见 [Android 文档](ANDROID.md)）。
- **新增/替换随包素材或第三方二进制时**：同步维护 `THIRD_PARTY_NOTICES.md` 的对应小节
  （换版本要同时改产品侧常量与本节表格，见各条目的「升级路径」）。

### 游戏帧率的采集权限（不随包分发任何提权组件）

PresentMon 的 ETW 会话只对管理员或 `Performance Log Users`（SID `S-1-5-32-559`）成员
开放。**包里没有提权助手**：2026-10-11 的「按需 UAC 独立助手」（`resources/fps-helper/`、
`native/fps_helper/`、`scripts/build_fps_helper.ps1`、`verify_fps_helper.py`）已整体归档到
`.scratch/product-fps-uac-20261011/archived-uac-helper/`，`build_onedir.ps1` 不再编译、校验或
打包它。

- **权限怎么拿**：设置页灵动岛帧率段的「授予采集权限…」按钮（`pet/fps_permission.py`），
  弹**一次**系统管理员授权窗口，把当前账户加入该组；桌宠本体始终普通权限运行。
  组成员关系只进**新登录令牌**，所以需要注销并重新登录后生效。
- **打包侧影响**：只用系统自带的 `powershell.exe` / `whoami.exe`，**不新增任何随包文件**，
  构建管线不变。
- **没验证的**：真实提权加组、重新登录后真实 ETW 会话、任何真实帧读数（本机从未执行）。
  口径见 [`SETTINGS-CHANGE-GATES.md`](SETTINGS-CHANGE-GATES.md) 2026-10-12 条。

## 二、Inno Setup 安装包（正式分发）

**只有一份通用脚本** `packaging\dsh-pet.iss`；变体靠 `/D` 定义选，**不存在**按变体
拆分的 `.iss`（脚本里再拼 `dsh-pet-<变体>.iss` 就是指向一个永远不存在的文件——
2026-10-31 收口前 `build_onedir.ps1` 的收尾提示正是这么写的）。构建脚本自己算这
条命令（`$variants` 表是短名 / exe 名 / onedir / AppId / 显示名的唯一一份）：

```powershell
# 一步到位：编译 dist-onedir\<shortname>-setup.exe（ISCC 由 -ISCC / $env:INNO_ISCC /
# PATH / Program Files 的 6.x|7.x 里找；找不到就只打印命令、构建照常成功）
powershell -ExecutionPolicy Bypass -File scripts\build_onedir.ps1 -Variant webm -Installer

# 只打印那条命令（不构建，机器可读：installer-args=...）
powershell -ExecutionPolicy Bypass -File scripts\build_onedir.ps1 -Variant gif -PrintInstallerCommand
```

四个变体的身份（`/D` 值；`-PrintInstallerCommand` 打印的就是这些）：

| 变体 | `MyAppShortName` / `MyAppExeName` | `MyAppId`（必须逐变体不同，否则互相覆盖卸载登记） | `MyAppDisplay` |
|---|---|---|---|
| webm-chat | `dsh-pet-standalone-webm-chat` | `{{3424d6cc-af3c-4383-8797-ab520b923aa6}`（`.iss` 默认值） | `dsh-pet-standalone (WebM Chat)` |
| webm | `dsh-pet-standalone-webm` | `{{ED2590E4-A968-4E8D-B7C4-75DFE012D0E9}` | `dsh-pet-standalone (WebM)` |
| gif-chat | `dsh-pet-standalone-gif-chat` | `{{7FE1EEDD-91DB-4F4B-834D-894DFE782256}` | `dsh-pet-standalone (GIF Chat)` |
| gif | `dsh-pet-standalone-gif` | `{{308454BF-3FD5-4A30-B0FF-1D23BF31DCF1}` | `dsh-pet-standalone (GIF)` |

`MyAppVersion` 由构建脚本从 `pet/__init__.py` 的 `__version__` 注入（`.iss` 里的默认值
只是兜底，写死就会与单一来源漂移）。**CI 不自己读版本、也不自己拼 `/D`**：
`build-windows.yml` 只传 `-Variant … -Installer`，身份与版本都从这张表来
（见第六节「Windows 安装包：CI 只传 `-Installer`」）。

**编译器版本**：`.iss` 用 `ArchitecturesAllowed=x64compatible`（Arm64 上可跑 x64），
该标识 **Inno Setup 6.3 起**才有，6.0–6.2 会报 unknown architecture；7.x 兼容。CI 用
choco 的现行版本（满足要求），并在构建前把 `ISCC.exe` 的绝对路径写进
`$env:INNO_ISCC`（`Find-ISCC` 认的第二个来源，仅次于 `-ISCC`），语言文件那一步再从
同一个路径派生 `Languages\`——整个 workflow 只有这一处路径假设。

**没有管理员权限时怎么拿到编译器**（2026-10-31 实测，本机账户不在管理员组）：

- 官方安装包 `innosetup-*.exe` 的 manifest 是 `asInvoker`，但 setup 脚本要提权，且
  没有 `/CURRENTUSER` / `/PORTABLE` 开关（二进制里搜不到这两个串）——标准用户跑它
  只会等来一个要管理员密码的授权框，**装不上**；
- 官方不提供 portable zip。`innoextract` 1.9（constexpr.org 的正式版）最高只认到
  Inno Setup 6.0.5 的 loader，解 6.7.4 报 `Unexpected setup loader revision: 2`；
  MSYS2 的 `mingw-w64-*-innoextract` 是 `1.9.r82` 开发快照（支持到 7.0.2），解出来
  的 `ISCC.exe` 可直接用，**不写系统目录、不装服务、不改注册表**。
- 因此"有管理员权限的机器 / 有编译器的 runner"仍是编译安装包的前提；无管理员时
  只能走上面这条隔离解包，且它不解决 `.iss` 本身需要的权限（编译不需要管理员）。

### 安装包验收（自动，可复现）

`scripts/verify_installer.ps1` 在**沙箱**里跑完三个场景并逐文件核对：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\verify_installer.ps1 `
    -SetupExe dist-onedir\dsh-pet-standalone-webm-setup.exe -Variant webm
# 有第二个版本的安装包时，-UpgradeSetupExe 会做真正的旧 -> 新升级（默认同版本覆盖安装）
```

- **第一步是 fail-closed 预检，任何安装/删除动作之前**（2026-10-31 复审 P2-11）：
  逐个查四个变体的 per-user 卸载登记 `HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall\{AppId}_is1`
  （外加按 `DisplayName` 兜一层改过 AppId 的旧包）；**发现任何一条就拒绝运行**并列出
  它查到的东西——沙箱安装会把登记覆盖成指向沙箱 `unins000.exe` 的版本、沙箱卸载再把
  它整个删掉，那是撤不回的改写，脚本不会替你清理用户注册表。注册表读不出来同样拒绝
  （"读不到"不等于"没有"）。`D:\dsh-pet`（用户真实部署）存在时只**提示**并且照旧永不
  触碰：任何指向它的 `/DIR` 都被 `Assert-InsideWork` 硬拒；
- `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` 里本产品的四个自启值走**快照 +
  还原**，不是拒绝（同日主线裁决）：拒绝会让真在用的机器永远跑不了验收，而这一步是
  构建阶段必须跑的。预检之后、任何安装动作之前，四个值（值名 + 数据 + **类型**，且
  `REG_EXPAND_SZ` 按未展开的字面量记）落成工作目录里的 `hkcu-run-before.json`；验收
  结束时（含异常/中途失败）在 `finally` 里逐项还原成快照里的样子，`report.md` 里给出
  每个值的**还原前后对照**。还原不回去就 fail-loud：报告照写，然后非零退出并指名用
  那份快照人工复原——绝不静默停在改动过的状态上。安装器在运行中新写的那条同样被这份
  快照覆盖（运行前不存在 ⇒ 还原时删掉）；与本产品无关的值一个字节都不碰；
- 工作目录 `<repo>\.scratch\45-release\installer-accept\<时间戳>\`，安装目录必须在
  里面；**显式拒绝** `D:\dsh-pet`（用户真实部署）与任何沙箱外的 `/DIR`；
- 子进程的 `APPDATA`/`LOCALAPPDATA`/`TEMP`/`TMP`/`USERPROFILE` 全指到沙箱；`/NOICONS`
  保证不往真实开始菜单/桌面写快捷方式（Inno 的 `{autoprograms}` 不受环境变量影响）；
- 三步：全新安装 → 造用户态（配置目录 + `<安装目录>\characters\` 里一套"下载过的"
  角色包）→ 覆盖升级 → 卸载；每一步都比对 sha256，最后落一张 `report.md`；
- **程序文件的判据是内容等价**（2026-10-31）：装完的程序目录必须与 payload 树
  （默认 `dist-onedir\<变体短名>`，也就是刚打包进 `setup.exe` 的那棵树，可用
  `-PayloadTree` 显式指定）**逐文件 sha256 一致**，且安装目录里不许有 payload 之外的
  残留——允许项只有两类：用户数据（`<安装目录>\characters\` 下的角色包）与卸载器自身
  （根目录 `unins*`）。报告里 `installer-wrote` / `mtime-changed` 仍列出，但只是信息栏：
  **不数安装器日志里 `Successfully installed the file` 的行数**——那行只数安装器决定写的
  文件，磁盘上多出来的旧版文件它一个都看不见（4.4.0 → 4.5.0 实测：日志 26775 行正好等于
  4.5.0 payload 文件数，安装目录却多出 156 个 4.4.0 残留），而"安装器逐个重写了每个文件"
  也不是 payload 的保证。参见「旧版升级会留下旧文件」。
  另外，只有能证明手上的 `setup.exe` 就是该 payload 树打出来的那个包（同一路径或
  sha256 相同）才做这个比对：`1-fresh` 在这一步如实报"没做逐字节比对"（包是别的版本时，
  拿错的清单比就是假红），`2-upgrade` 则直接判红并指名怎么给 payload（
  `-PayloadTree` 或传本地构建产物）——升级结果的程序文件没有内容依据就不放行；
- 发行包不得夹带开发机素材：`<安装目录>\characters\` 里有内容即判红（内置素材在
  `_internal\assets\characters`），`videos\events|random`、`frameseq\events|random`
  也不许出现在包里（`-AllowDevAssets` 只降级成告警）；
- 卸载会触发产品 `--uninstall-cleanup`，它动的是**真实用户态**：脚本先快照
  `~/.claude/settings.json`、无论成败都还原（自启项由上面那四个值的快照统一管）；
  发现真实 dsh profile 里装着本产品桥接插件时默认**拒绝执行**
  （`-AllowAgentStateMutation` 才继续）。
- **本机实测可以跑**（2026-10-31 放宽后）：这台机器的 HKCU Run 里确实有
  `dsh-pet-standalone-webm-chat`（指向 `D:\dsh-pet`），它现在是被**快照 + 还原**的，
  不再挡住验收；四个 AppId 的卸载登记在本机都不存在，所以预检放行。真跑一次的判据是
  `report.md` 里那张「snapshot -> restore」表前后一致 + `reg query` 前后逐字节相同。
  以前那段"本机会被预检挡住、要先人工删自启项"的说明已作废（那是把 Run 值也算进拒绝
  面的后果）。
- **只能真人做的**：安装向导的观感（语言、按钮、目录选择页、暗色模式）、控制面板
  里的卸载入口、装完立即运行那一步的交互。

#### 旧版升级残留：`[InstallDelete]` 已修（2026-10-31 实测 → 复验）

`.iss` 的 `[Files]` 只有 `ignoreversion recursesubdirs createallsubdirs`，是**覆盖**语义：
升级只覆盖 payload 里的同名文件，不删除"旧版有、新版没有"的文件。实测 4.4.0 → 4.5.0 后
安装目录残留 **156 个** 4.4.0 文件（44,497,858 B ≈ 42.4 MiB，全在 `_internal\` 下）：
`_internal\*.cp311-win_amd64.pyd`（旧解释器 3.11 的扩展，本版随包的是 `python313.dll`）、
`_internal\python311.dll`、`api-ms-win-*.dll`、`msvcp140.dll`/`ucrtbase.dll`，以及 61 个
旧包元数据文件（`numpy-2.4.6.dist-info`、`certifi-2026.10.19.dist-info`、
`tzdata-2026.5.dist-info` 等，与新 payload 的 `numpy-2.4.4`/`certifi-2026.6.17`/
`tzdata-2026.2` 并存）。正向比对（payload 的每个文件都在盘上且 sha256 一致）**全绿**，
残留是靠反向比对（`payload-leftover`）才看见的。

修法（已落地）：`.iss` 加一段 `[InstallDelete]`，在铺文件之前删程序文件区——

```ini
[InstallDelete]
Type: filesandordirs; Name: "{app}\_internal"
```

Inno 在复制文件**之前**处理这一节，所以新版铺上去时 `_internal\` 是空的，旧文件不可能
存活。只删 `_internal`：顶层 exe 由 `[Files]` 覆盖，不必另删；**绝不删 `{app}\characters`**
——它是角色包的写根（`pack_runtime.characters_root` 的契约是"素材装到程序目录"），用户
自己装的素材包躺在里面。两条都由 `tests/test_installer_variants.py`（契约 7）守：`[InstallDelete]`
必须有 `_internal`，且任何删除段（`[InstallDelete]` / `[UninstallDelete]`）都不许出现
`characters` 或整个 `{app}` 根。

复验（同一套内容判据，`installer-accept/upgrade-run4`，官方 v4.4.0 → 本版，`webm-chat`）：
`payload-checked=26775 payload-missing=0 payload-mismatched=0 payload-leftover=0`，退出码 0；
用户数据一栏仍是 `config + packs kept (sha256 identical)`。安装目录文件数 26936 → 26780
（差值正是那 156 个）。**已知取舍**：`_internal` 在复制阶段是先删后铺，安装中途失败
（断电/用户取消）会留下一个不完整的程序目录——重跑安装即可修好，卸载器的运行日志在
`{app}` 根上不受影响；换来的是"升级后不留旧依赖"。

安装包特性：

- 免管理员（`PrivilegesRequired=lowest`），默认装 `%LOCALAPPDATA%\Programs\...`，向导中**用户可自行选择任意盘符**
- 创建开始菜单/桌面快捷方式；装完可选立即运行
- 控制面板可卸载；卸载时在删除 exe **之前**调用 `--uninstall-cleanup`（自启项 /
  Claude hooks / DSH 桥接插件），退出码与失败记录见 `[Code]` 段与配置目录里的
  `uninstall-cleanup.log`。安装目录里的 `_MEI*` **不再按名字通配删除**（见第五节）
- 语言：简体中文 + English

## 三、冒烟验证清单

1. 启动 `dist-onedir\<name>\<name>.exe`，8 秒后确认进程存活
2. **系统临时目录无新增 `_MEI*`**（onedir 根本不解压）
3. exe 同目录无 `_MEI*` 残留
4. 退出后进程全部结束
5. `_internal\resources\presentmon\` 下有采集后端与它的 `LICENSE.txt`（构建期已自动校验
   名称 / sha256 / x86-64，见上面「随包分发的第三方二进制」）
6. `_internal\resources\` 下**没有** `fps-helper\`（提权助手已归档，不随包）
7. `_internal\resources\rapidocr_models\` 下有三个 `.onnx` 与 `LICENSE.txt` /
   `MODEL_LICENSES.md`，`_internal\rapidocr\` 下有 `config.yaml` /
   `default_models.yaml`（构建期已自动校验模型名称 / sha256，见上面「随包的本地 OCR 模型」）；
   点一次「截图 → 提取文字」应能认出选区里的文字。
   **注意**：上面那三样是**资源**，看得见；第二件致命的东西是**引擎模块本身**
   （`pet.screen_capture.ocr`，动态 seam 的目标，只在产物内嵌的 PYZ 里，目录里看不到），
   它由 `verify_rapidocr_models.py --app-dir` 从模块图里读出来判——手工冒烟时如果
   「提取文字」是灰的，先跑这条门，别再去看模型目录（模型全在也照样会灰）
8. **FPS 开关打开、当前账户不在 `Performance Log Users` 组时**：岛上那段不显示任何数字，
   而是采集链路自己的权限原文；设置页帧率段出现「授予采集权限…」按钮
   （本机没有验证过真实加组后的采集，见上面「游戏帧率的采集权限」）
9. `_internal\assets\icon.ico` 在包里（419 110 字节、10 档尺寸），启动后窗口标题栏
   是桌宠图标而不是系统通用图标。缺了这一件产品不崩、构建也不报错，只是图标静默
   消失，所以接线由 `tests/test_application_icon.py` 的打包契约测试守住
   （见上面「运行期应用图标」）。
   **本机实测**（真实 `windows` 平台插件，非 offscreen）：`setWindowIcon(load_application_icon())`
   之后 `WM_GETICON(ICON_BIG)` 拿到真实 HICON 句柄，不调那一行时 big/small 都返回 0
   （= 系统通用图标）；标题栏截图见 `.scratch/appicon/titlebar.png`。
10. `_internal\LICENSE` 与 `_internal\THIRD_PARTY_NOTICES.md` 在包里，后者含内置点击音的
   完整 MIT 正文。同样是"缺了不报错"的一类，见上面「随包的许可与声明」。
   **本机实测**（最小 onedir 探针，非产品变体）：`_MEIPASS/LICENSE` 与
   `_MEIPASS/THIRD_PARTY_NOTICES.md` 都在，MIT 正文逐字命中；原始输出见
   `.scratch/packaging-final-20261017/evidence.txt`。
11. **no-chat 变体的收费 TTS 凭据能存住**：`_internal` 里有 `keyring` 包，冻结进程里
   `keyring.get_keyring()` 解析出真实后端（Windows = WinVaultKeyring）。少了它，
   MiMo / 豆包这类要 API Key 的后端在 no-chat 包里**永远**自报「没配 Key」，而设置页
   还会报「已保存」。**本机实测**同上（同一次探针；消融对照：修复前参数的同类探针
   `import keyring` 直接 `ModuleNotFoundError`，而**构建阶段不报任何错**）。现在这一条由
   产物侧清单兜住：`verify_bundle_tts.py --app-dir` 的 `MINIMUM_MODULES` 含 `keyring`，
   真产物实测"修复前参数判缺、修复后不缺"（同 `evidence.txt`）；构建期以退出码 4 中止。

## 四、无 Chat 变体兼容性

无 Chat 入口使用 `packaging/pet_entry_no_chat.py`，构建规格明确排除 `pet.chat`
（**只排它**）。配置仍可能来自曾经启用 Chat 的用户目录，因此运行时
`Config._migrate_plaintext_keys_to_keyring()` 对缺失的 `pet.chat` 只跳过迁移，
不能让配置加载失败；除该明确缺失模块外的导入错误仍应抛出。

### 声明型数据的 `--add-data` 由声明层派生（2026-11-29）

**改的是打包输入，不是装载策略。** 每份 `module.toml`、包目录里的样式表与
`harness_contracts`、`pet/` 下那三个数据目录（`menu_templates` / `model_catalog` /
`persona_presets`）、以及声明里 `bundled_data` 认领的数据根（助手的 `assets/skills`），
过去是三个构建脚本各自手写的 15–18 行 `--add-data`。三份抄本 = 三份会漂的真相源：
新增一个模块要在三个脚本里各补一行，漏一处**不报错**，只在那个平台的产物里静默回退到
静态清单（或少了样式表退回默认观感）。

现在只有一份实现：`scripts/packaging_datas.py`。

- **名册来自磁盘**：`pet/module_manifest.discover()`（装载期与打包期同一份实现），
  脚本里没有任何模块 id 列表；
- **载荷按规则派生**：`pet/<目录>` 里除 `.py` 之外的一切——PyInstaller 看不见的、
  被丢在磁盘上的东西，就是必须走 `--add-data` 的东西；
- **变体闸门同源**：no-chat 的判定直接读 `scripts/dynamic_hidden_imports.py` 的
  `EXCLUDED_IN_NO_CHAT`，与构建脚本的 `--exclude-module` 是同一个判据的两个投影；
- 三端只差 `--platform`（Windows `;`+反斜杠，POSIX `:`+正斜杠），参数向量由脚本按行读入。

**`*.spec` 是产物，不是源。** PyInstaller 生成的
`dsh-pet-standalone-<变体>.spec` 落在仓根（`*.spec` 被 `.gitignore` 挡着），三端都不读它：
去 `.spec` 里补 `--add-data` **不会进任何构建**（2026-11-24 的 model_catalog 事故正是
"测试绿、产物缺"同时成立）。也**不要**用 `--specpath` 把它挪进构建目录——PyInstaller 6.x
按 *spec 所在目录* 解析相对的 `--add-data` 源（不是 cwd），实测
`--specpath out/spec` + `--add-data "data:data"` 直接
`ERROR: Unable to find '…/out/spec/data'`。挪位置必须连带把每个数据源改成绝对路径，
那是要真跑一次构建才能验收的改动。守卫：`tests/test_module_manifest.py`。

### chat 的 `module.toml` 只随 chat 变体（2026-10-24 修正）

排除模块与带上数据是两件对着干的事：`--exclude-module pet.chat` 之后若还
`--add-data "pet/chat/module.toml;pet/chat"`，产物里会出现一个**只有 module.toml、
没有 `__init__.py`** 的 `pet/chat/` 目录——那是 PEP 420 命名空间包而不是模块。
冻结态下 `pet.features.load_declared` 查的是 PYZ 模块表（`pet.chat` 不在里面），
于是这份声明被判成「入口不存在」的坏声明并在 import 期抛
`ModuleManifestError`：**主进程和 `--settings` 都起不来**。同一根因还让
`pet/__main__._chat_available()` 把缺模块的产物判成「有 chat」（旧判据是
`find_spec(...) is not None`，命名空间 spec 会骗过它），设置进程于是带
`include_ai=True` 去构造不存在的 AI 设置页。

现在：chat 与助手的声明/载荷由 `scripts/packaging_datas.py` 按变体闸门派生
（`EXCLUDED_IN_NO_CHAT` 与 `--exclude-module` 同源，见上一节）；可用性判据统一为
`pet/module_manifest.py::module_present`（有 spec **且** `spec.origin` 非空，与冻结
产物的入口检查共用一份定义）。**异常策略没有放松**：声明在、模块不在照旧抛错，
修的是构建输入。守卫：`tests/test_module_manifest.py` 的 `TestChatGating`、
`TestChatBuildProbe`、`TestNoChatProductBoot`。完整证据见
[`PR-REPORT-NONCHAT-MANIFEST-2026-10-24.md`](PR-REPORT-NONCHAT-MANIFEST-2026-10-24.md)。
注意已经发出去的旧 no-chat 包仍是坏的（带声明的产物一启动就抛），只能靠重发修。

**核心代码引用可选包的地方都要门控**（2026-10-25 复审第二轮）：`--exclude-module` 只
影响产物，源码树里那个 import 照样能跑通，所以"本地全绿、包一启动就炸"是这条链的默认
失败形态。no-chat 变体把 `pet.chat` **和** `pet.assistant` 一起排掉，核心侧任何
`pet.assistant.*` 的引用都必须是"查表 → 有才 import"（判据同上面那一条
`module_present`，两个包一起问：助手硬依赖 chat 的工具内核）。现有例子：
`pet/services/assistant_panels.py`（外部配置发布后通知已存在的助手面板，
`AppShell._apply_external_config_change` 每次保存都会走）。不许用 `try/except
ImportError` 兜底——那会把真正的坏依赖一起藏起来。守卫：
`tests/test_assistant_panel.py` 的
`test_external_config_apply_never_imports_the_assistant_in_a_no_chat_build`
（查表说不存在 → 返回 0、零 import、不假装刷新过）。

### `keyring` 四个变体都带（2026-10-17 修正）

2026-10-17 之前，三个构建脚本把 `keyring` 与 `pet.chat` 一起排除在 no-chat 变体之外
（Windows 是 `--exclude-module keyring`，Linux/macOS 是 `excludes="pet.chat,keyring"`），
收集参数 `--collect-all keyring` 只挂在 `*-chat` 分支里。这个组合是错的：

- 语音报时设置页（`pet/voice/chime_settings.py`）**刻意不依赖 `pet.chat`**（历史事故：
  设置页在打包版整体打不开），它在 chat / no-chat 两条链路上都注册；MiMo 与豆包这两个
  收费后端的 API Key 字段因此对所有变体都可见；
- 凭据只走 `pet/tts_secrets`：钥匙串优先，写不进去就退化为**写它的那个进程**的内存；
- 设置页默认跑在**独立进程**（`settings_process_isolation`，见 `pet/config.py`），
  真正合成的 `VoiceChimeService` 在主宠进程。于是包外无 keyring 时：用户填了 Key、
  界面报「已保存（仅本次运行）」，主进程读到的却是空串，收费后端永远自报「没配 Key」，
  而界面上没有任何一处说得出原因。

所以现在：`--collect-all keyring` 在**四个变体 × 三端**都无条件生效，`keyring` 不再出现
在任何排除清单里；no-chat 只排除 `pet.chat`。守卫是
[`tests/test_packaging_keyring_notices.py`](../tests/test_packaging_keyring_notices.py)
（构建参数清单）＋ [`tests/test_tts_secrets.py`](../tests/test_tts_secrets.py)（跨进程读不到
的行为回归）。界面对这条链路的说法：写失败时行状态是「没能保存上（只在本进程内存，重启
就没了）」并弹一次提示，**不再**出现「已保存」或「本次运行有效」这类承诺。

**产物侧还有一道门**：`scripts/verify_bundle_tts.py` 的兜底清单
（`MINIMUM_MODULES`）里加了 `keyring`——三端构建在 PyInstaller **之后**都会跑它的
`--app-dir`，少带 keyring 即以退出码 4 中止。只钉脚本里的 `--collect-all` 不够：
`--collect-all` 在包收集不到时只打一行 WARNING 就继续（这正是那个脚本存在的理由）。
真产物实测：修复后的参数 keyring 在包里、修复前的参数（`--exclude-module keyring`）判缺，
原始输出见 `.scratch/packaging-final-20261017/evidence.txt`。

打包验收至少包含：

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
python -m pytest -q tests/test_chat_subsystem.py::test_no_chat_packaging_uses_isolated_entrypoint
python -m pytest -q tests/test_config_key_migration.py
python -m pytest -q tests/test_packaging_keyring_notices.py tests/test_tts_secrets.py
```

## 五、注意事项

- **开机自启**：onedir 不需要 `start /D` 切目录（无解压），`pet/autostart.py` 现有命令无害可保留
- **`_MEI` 遗留清理按归属，不按名字**：`pet/app.py` 启动时仍调用
  `_cleanup_stale_runtime_dirs`，但 `pet/runtime_cleanup.py` 现在的候选前提是本产品
  自己的归属标记（`_MEIPASS` 里的 `.dsh-pet-runtime-owner`，两个冻结入口启动时写）：
  名字（`_MEI数字`）+ 年龄只用于筛选，**没有标记的目录一个字节都不动**——系统 Temp
  里的同名目录属于别的 PyInstaller 应用，按名字通配删除等于清别人的解包资源。
  链接/junction/重解析点不跟随，删除前复核归属与身份（防扫描与删除之间的替换）。
  因此**旧 onefile 版本留下的 `_MEI`（无标记）不会被自动清理**：这是刻意的安全降级，
  要清就人工确认后删。卸载侧同理：ISS 已去掉 `{app}\_MEI*` 通配条目
- **冻结入口的参数分流**：`--uninstall-cleanup` 与 `--settings` 都在 `import pet.app`
  之前分流（否则会拉成一只完整桌宠）；卸载清理的退出码非 0 时，卸载日志记录退出码，
  交互式卸载还会弹提示，结果同时追加到配置目录的 `uninstall-cleanup.log`
- **本机遗留旧自启项**：注册表 `HKCU\...\Run` 里的 `DesktopPet = E:\software\AI\AI的有用工具\打字统计\dist\DesktopPet.exe` 是 7 月的旧 onefile 构建（无 `start /D`、解压在 C 盘 Temp），建议删除或替换，避免开机双桌宠 + 继续污染 C 盘
- GIF 变体体积大（800MB+），zip/安装包较慢；WebM 变体约 124MB

## 六、CI 验证与三端手动构建（2026-10-11）

### 手动运行三条构建工作流

`build-windows.yml` / `build-macos.yml` / `build-linux.yml` 都支持
Actions → *Run workflow* 手动运行，两个输入：

| 输入 | 默认 | 作用 |
|---|---|---|
| `source_ref` | 空 | 要构建的 ref/SHA。留空 = 触发本 workflow 的 ref（事件默认检出）。三端对齐同一棵树时三端填**同一个提交** |
| `upload_artifacts` | `false` | 是否把产物上传为 Actions artifact。手动默认**不上传**（不往公共仓库堆大产物）；`v*` tag 推送始终上传 |

手动运行**不会**创建或改写 Release：`Publish Release` 只在 `push` + `refs/tags/` 时执行，
tag 推送的既有发布行为不变。每个工作流会把「这次构建的是哪棵树 + 装了什么」写进 run
summary（`git rev-parse HEAD`、`github.sha`、`python --version`、`pip freeze`；node
版本只在 Windows/macOS 宿主 runner 上记录，Linux 容器无 node 且构建链不用它）
——三端 artifact 对不对得上，看这一步的 SHA。

`pr-test.yml` 同样是 PR/push/手动三种触发：手动运行也有 `source_ref`，用于三端跨平台
对齐同一棵树。**PR 事件仍检出合并提交**（`refs/pull/N/merge`，见 run summary 里同时
记录的 head sha 与 merge sha）——"集成后才有红绿判定"的语义不为对齐需求让步。

### Linux 构建基线：ubuntu:22.04 容器 + uv Python（issue #432，2026-11-10）

**Linux 包的 glibc 基线 = 构建机基线**：PyInstaller 在 Linux 上会把构建机上解析到的
动态库依赖整份拷进 `_internal/`（libX11/libgtk/libcrypto/libstdc++ 等），Python 本体
的 `libpython` 也随构建环境进包。2026-11 定位（issue #432）：`ubuntu-latest` 别名早已
整体漂到 24.04（glibc 2.38），叠加 `actions/setup-python` 的 CPython 工件也换到
24.04 基线重编——**此前所有已发布 Linux 包在 Ubuntu 22.04 上启动即
`GLIBC_2.38 not found`**，且全程零告警（没有任何仓库提交引入过它）。两条基线因此钉死：

1. **`container: ubuntu:22.04`**（不是 `runs-on: ubuntu-22.04`）：托管镜像别名/标签
   会漂移、会退役，退役即静默复发；jammy 容器全生命周期 glibc 恒为 2.35。
2. **uv 管的 CPython 3.11**（`uv python install` + `uv venv`，不用 setup-python）：
   python-build-standalone 系构建实测 `libpython` 底线 GLIBC_2.17，带校验和、不受
   上游工件重编漂移影响。

产物地板由 `scripts/check_elf_symbol_floor.py` 硬门（`build_linux.sh` 每变体出包后
调用，Windows/macOS 不适用）：任何 ELF 引用的 GLIBC > 2.35 或 GLIBCXX > 3.4.30
（jammy 系统上限）即构建失败——runner 镜像、Python 工件、pip wheel 任一环节再漂移，
出包当场红。守卫测试：`tests/test_elf_symbol_floor.py`（门禁行为 + 接线）、
`tests/test_ci_workflows.py::TestLinuxBuildBaseline`（容器与 uv 接线）。

Fcitx 插件（`scripts/build_pyside6_fcitx_plugin.sh`）不受影响：它只用系统 Qt6 dev 包
（jammy = 6.2）做 CMake 目标配置，私有 QPA 头文件仍按 PySide6 的 Qt 精确版本从
qtbase.git 取并覆盖，最终链接改写回 PySide6 自带 Qt——该脚本设计未变。frameseq
缓存 key 只含平台串/Python 次版本/包版本，不含发行版——切容器不触发 28 min 重转。

### 帧序列素材在 CI 里怎么来

**PetCore Windows 单独构建**走 `scripts/build_petcore.ps1`。自 2026-12-27 起默认输出到
`dist-petcore/dsh-pet-core/`，工作文件、spec 和 `check.json` 落在 `dist-petcore/` 内。
旧版仍用 `scripts/build_onedir.ps1` 输出到 `dist-onedir/`。两个包分别使用
`petcore/integrations/dsh-pet-bridge/` 和 `integrations/dsh-pet-bridge/`，5.0 显式排除旧版 `pet` 包。
参见[构建命令](PETCORE-GUIDE.md#候选构建)与[实测结果](PR-REPORT-PETCORE-ISOLATION-2026-12-27.md)。

4.5 的 `assets/skills` 由助手声明，Git 默认忽略。PyInstaller 6.22.3 找不到该目录时会中止。
本地构建不带附加技能的测试包可预建空目录。正式分发前按[技能来源说明](BUNDLED-SKILLS-PROVENANCE-2026-11-26.md)检查内容和许可。
PetCore 不读取该目录，4.5 生成源码清单时也跳过 `dist-petcore/`。

PetCore 构建脚本读取
`packaging/petcore-webp.txt`，在独立目录准备深深的 38 段帧序列。完整缓存可复用，
缺失或过期时按当前编码档从 WebM 生成。其余 68 段默认走 WebM，106 个原片全部保留。
构建会用成品 `--check --strict --frameseq auto` 核对两类数量。更换片目时一并核对清单、
构建校验和 `tests/test_petcore_candidate_packaging.py`。见[混合动画打包报告](PR-REPORT-PETCORE-MIXED-BUILD-2026-12-21.md)。
清单也随角色安装。自动模式会忽略升级遗留的其他帧目录，并跳过此角色的空闲转换。
以下 CI 全量转换要求适用于原版桌宠的构建流程。

`assets/characters/<角色>/frameseq/` 是刻意不入库的派生产物（`.gitignore`），干净检出里
必然没有；而构建对素材整树拷贝 `assets/characters`（缺了不报错）。因此三条 build
工作流在构建前都会跑一次：

```bash
python scripts/prepare_frameseq_bundle.py --character shenshen
```

顺序是「先验证 → 缺才转 → 转完再验」：素材已完整（缓存命中）直接跳过转换；不完整才跑
`tools/convert_frameseq.py --character shenshen --include random,events`（`--include`
不可省：该 CLI 默认只转热集 11 段，而构建门要**全树 106 段**），全量冷转约 28 min。
两个变体共用这一次素材准备，不重复转。

- **缓存**：`actions/cache` 缓存 `assets/characters/*/frameseq`，key 由
  `python scripts/prepare_frameseq_bundle.py --print-cache-key` 算出 = 源 webm 摘要 +
  转换器/供给实现摘要 + 当前编码档 + 平台/Python/Pillow/imageio-ffmpeg 版本。命中即近零
  成本；**坏缓存不会被盲跳过**（唯一放行依据是验证器的真实退出码，陈旧档 / 半成品世代
  目录 / 源身份不符都会被判红并触发重转）。
- 缓存内容是**本仓库公开源素材的派生物**，不含任何 secret，也不是发布产物。
- **硬门在脚本里，不在 workflow 里**：`scripts/build_onedir.ps1`（非 GIF 变体）、
  `scripts/build_macos.sh`、`scripts/build_linux.sh` 都在 PyInstaller 起跑前调用
  `scripts/check_frameseq_bundle.py`，非零即中止构建。GIF 变体跳过本门：它打包
  `assets/characters_gif`（`convert_to_gif.py` 直出），没有 frameseq 这一层。
  本地构建与 CI 因此是同一口径。

### Windows 安装包：CI 只传 `-Installer`（2026-10-31）

`build-windows.yml` 不再在 workflow 里手写 `/D` 参数表，只给构建脚本一个开关：

```powershell
& "$env:GITHUB_WORKSPACE\scripts\build_onedir.ps1" -Variant $VARIANT -Installer
```

- 身份（短名 / exe 名 / onedir / AppId / 显示名）与版本号只有 `$variants` 一份。
  以前 CI 里那份 `$chat` / `$webm` 手抄表是第二个漂移入口：`$chat` 只传版本、其余
  四项靠 `.iss` 默认值兜住，`.iss` 默认值一改两边就不一致，而 CI 看不出来。
- `ISCC.exe` 的位置在 `Resolve ISCC path` 里定**一次**（choco 装在
  `Program Files (x86)\Inno Setup 6`），写进 `$env:INNO_ISCC`；语言文件那一步从
  同一路径派生 `Languages\`。定位早于构建：路径一变就在 30 分钟的构建之前硬失败。
- 找不到编译器时脚本直接抛错（并在消息里列出它找过的位置与可直接粘贴的完整命令），
  run 因此不会"绿着"产出一个没有 `setup.exe` 的包。
- 机器守卫在 `tests/test_ci_workflows.py::TestWindowsInstaller`：构建步骤必须传
  `-Installer`；workflow 全文不许出现 `/DMyApp…`、`& ISCC`、`__version__`；
  步骤里传的每个开关都要在 `scripts/build_onedir.ps1` 的 `param()` 里真实存在
  （拼错会静默变成位置参数，这是 PowerShell 的坑）。身份 ↔ 文档的对应另由
  `tests/test_installer_variants.py` 守着：脚本**算出来的** AppId 必须就是文档里
  记的那个。

### 本批未覆盖（如实）

CI 这一层只做了 test/build 门、安装包编译与元数据记录：**没有**新增启动/退出冒烟
（`--uninstall-cleanup` 会动 hooks 与注册表，不当冒烟用），启动与退出验证仍是实机欠项。
macOS / Linux 的真实构建必须在对应 runner 上跑过才算通过——本机（Windows）只验证了
工作流的静态结构、shell 脚本语法与素材供给入口的真实命令行为。

*（内容由AI生成，仅供参考）*


## petcore 0.2.0 提醒域历法依赖（2026-10-24）

`fun.festival`从已安装的扩展代码动态导入`lunar_python`，静态分析Core入口不足以发现依赖。`scripts/build_petcore.ps1`显式使用`--collect-submodules lunar_python`；现有requirements继续负责安装lunar-python，未新增网络历法服务。签文/节日表及文案随各扩展的host源文件分发，不读取旧pet业务模块。

本轮有构建参数门禁与源码真实历法用例；隔离`.venv`没有PyInstaller，本阶段没有生成或运行新的冻结候选包。不能把该门禁说成安装包验收通过。扩展ZIP清单/依赖打包后运行、Smart App Control实际探针留到后续分发阶段；不得导入信任证书或关闭安全策略规避运行阻断。见[E报告](PR-REPORT-PETCORE-P4C3-E-2026-10-24.md)。

## 候选包隔离输出（2026-10-24，T08）

`scripts/build_petcore.ps1` 新增两个参数，用于「不污染根 `dist/`、不覆盖既有安装」的候选包构建：

| 参数 | 作用 |
|---|---|
| `-OutputRoot <dir>` | `--distpath/--workpath/--specpath`、`--check` 结果与 Inno 的 `/O` 输出全部收束到该目录；拒绝仓库根目录，拒绝已含 `dsh-pet-core-setup.exe` 的目录（不静默覆盖） |
| `-PythonPath <exe>` | 指定构建解释器；默认项目 `.venv/Scripts/python.exe` |

`-Clean` 只传 PyInstaller 的 `--clean`，**不删除任何目录**；`tests/test_petcore_candidate_packaging.py` 锁定这两个参数与「无删除语句」的事实。

示例（本机开发证书签名）：

```powershell
pwsh -NoProfile -ExecutionPolicy Bypass -File scripts/build_petcore.ps1 `
  -Clean -Installer -SignThumbprint 217337C099EC8624AC481BFC9F3E1664D0A442E1 `
  -OutputRoot .scratch/petcore-p4c3-distribution/t08/dist
```
## 冒烟必须等待 GUI 子系统进程（2026-10-26，L095）

`-Windowed` 产物是 **GUI 子系统** exe：PowerShell 用 `& $exe --check --strict --out …`
调用时**不等待进程退出**。实测同机同一个已签名 exe：

```text
& $exe --check --strict --out <path>      → elapsed_ms=52   exists_now=False  $LASTEXITCODE=(空)
& $exe --check --out <path> | Out-Null    → elapsed_ms=698  exists_now=True   exit=0
```

后果是构建在 dist 已经生成的情况下抛「找不到路径 …\check.json」，而报告稍后才由子进程写出；
也就是说这道门一直在读上一份报告或直接崩，**没有真正校验任何东西**。现在脚本改为：

```powershell
$smoke = Start-Process -FilePath $exe -Wait -PassThru -NoNewWindow `
    -ArgumentList @("--check --strict", "--out", "`"$checkOut`"")
if ($smoke.ExitCode -ne 0) { throw "packaged --check --strict failed" }
```

并额外断言报告存在、且 `LastWriteTimeUtc` 比构建前更新（用时间戳识别旧报告，脚本里仍不出现
`Remove-Item`）。成功时会打印
`check: menu_template=json characters=N builtin_images=M strict=True`。
`tests/test_petcore_candidate_packaging.py::test_smoke_waits_for_the_windowed_exe` 锁定这条。

## petcore P5 更新安装器边界（2026-10-25）

P5 的 Core 更新服务只消费已发布的 Windows 安装器资产，不改变现有 onedir 资源收集规则。构建机必须在项目专用环境生成安装器，并把实际文件名、大小和 SHA-256 写入 manifest；客户端不接受手填摘要或未声明大小的资产。

当前开发机只验证了源码 `--check`、更新模型/下载器和冻结条件测试；`.venv` 中没有 `PyInstaller` 模块，未生成候选安装器。冻结 Windows 安装器的关闭旧进程、替换、重启、回滚由候选包验收任务在另一台机器完成；本轮不覆盖现有安装和不上传 Release。

## Smart App Control 拦截 setup / 卸载器：签卸载器（2026-10-27）

**症状**：本机装过一次 petcore 后，`setup.exe` 与 `uninstall.exe` 都会弹出「智能应用控制
已阻止此应用」。

**定性（同一台机器、只读事件日志）**：

```text
VerifiedAndReputablePolicyState = 1          # Smart App Control 处于「开启」（强制）
Microsoft-Windows-CodeIntegrity/Operational:
  2026-10-27 01:25:37 / 41 / 57、01:26:02   id=3077 + 3118（Smart App Control Block Details）
    … explorer.exe attempted to load E:\dsh-pet-core\unins000.exe that did not meet the
      Enterprise signing level requirements or violated code integrity policy
      (Policy ID:{0283ac0f-fff1-49ae-ada1-8a933130cad6})
Get-MpThreatDetection                        # Defender 0 条检出，不是杀毒误报
```

同时能看到 `2026-10-24 22:05` 一次**未签名**的 `dist\dsh-pet-core-setup.exe` 也被 3077 拦过。
也就是说：**SAC 只看签名**，被拦的恰好是「安装时才生成、从未签过」的 `unins000.exe`，
而用开发证书签过的 `setup.exe` / `dsh-pet-core.exe` 在这台机器上是放行的——实测
`dist\dsh-pet-core\dsh-pet-core.exe`（签名 `CN=DSH Pet Core Dev`）跑 `--check` 退出码 0、
事件日志 3077 增量为 0。

**修复**：

| 位置 | 改动 |
|---|---|
| `packaging/petcore/petcore.iss` | `#ifdef SignUninstaller` → `SignTool=devsign` + `SignedUninstaller=yes`（Inno 在安装时用它签 `unins000.exe`） |
| `scripts/build_petcore.ps1` | 带 `-SignThumbprint` 时给 ISCC 传 `/Sdevsign=… -Path $q$f$q` 与 `/DSignUninstaller=1`；不带时行为不变 |
| `scripts/sign_artifact.ps1`（新） | 单文件签名（SHA256 + 时间戳，时间戳不可达则退回无时间戳），充当 Inno 的 SignTool；本机没有 Windows SDK 的 `signtool.exe` |
| `scripts/install_dev_cert.ps1`（新） | 换测试机时把公钥 `.cer` 装进 `CurrentUser\Root` + `TrustedPublisher`（`-Check` 只校验）；拒绝导入带私钥的文件 |

**实测验收**（`.scratch/verify_sac_install.ps1`，静默装到 `.scratch/sac-install`）：

```text
setup 签名                 Valid / CN=DSH Pet Core Dev
installer exit code        0
dsh-pet-core.exe ->        Valid / CN=DSH Pet Core Dev
unins000.exe ->            Valid / CN=DSH Pet Core Dev     ← 修复点
已安装 exe --check         exit 0，报告已写出
uninstaller exit code      0，安装目录已删除
3077 新拦截事件            0
```

**边界**：

- **不改安全策略**。SAC 一旦关闭，只能重置/重装 Windows 才能重新打开，所以本项目从不替用户
  关它；上面（以及 2026-10-24 那条「不得关闭安全策略规避运行阻断」）仍然有效。
- 自签证书只在你自己的测试机上成立：**换机器必须先把 `dsh-pet-core-dev.cer` 装进
  该机的 `CurrentUser\Root` + `TrustedPublisher`**，否则同一个 setup 照样被拦。
- 对外分发时自签证书不够：SAC 的「有信誉」判定看的是 CA 签发者与云端信誉，正式发布要换成
  受信任 CA 的代码签名证书（EV 证书有即时信誉），并对 setup、主程序、卸载器三处都签。
- Inno 的 `SignedUninstaller` 依赖构建机上 `pwsh` 在 PATH 里（签名工具就是那个脚本）；
  正式发布应换成 `signtool.exe` 走同一套 `/S…=` 定义。
