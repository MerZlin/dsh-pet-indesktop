# petcore 致谢 · 3D 纪念品陈列柜

> 2026-12-22，基线 `feat/petcore-vpet-architecture` 的 `f464971d`。延续[致谢独立页](PR-REPORT-STORAGE-THANKS-PACKS-2026-11-01.md)和[设置页验收约定](SETTINGS-CHANGE-GATES.md)。

> 前六节为 L230 历史快照。高清原画、独立检视进程与两个开关的当前结果见文末 L231。

## 一、核心特性

设置 → 致谢默认显示原名单。在「纪念品」中点击双面镭射票、拍立得、小卡或银葱双闪徽章即可检视。拖动、悬停和方向键改变视角，滚轮或加减键缩放，F 翻面，R 顺时针旋转，双击或 Home 复位，Esc 返回最近一件。四件物品均离线展示。没有新增偏好、菜单项、解锁或账户状态。原名单的刷新、签名和设置事务保留。

## 二、修改文件说明

以下以 `git diff --numstat` 和新增文件的 `git diff --no-index --numstat` 计。除注明的修改外均为新增，没有删除文件。UI 文件相对 `petcore/ui/settings/`，图像和清单相对 `petcore/community/data/souvenirs/`。

| 文件 | 增删 | 内容和用途 |
|---|---|---|
| `page_thanks.py` | +27/−5 修改 | 复用任务分页，避免隐藏名单撑高展柜，保留搜索及名单生命周期 |
| `style.py` | +2/−1 修改 | 检视窗继承设置背景与键盘焦点色 |
| `souvenirs/__init__.py` | +1 | 隔离展示组件，避免常规设置直接加载 GL |
| `souvenirs/art.py` | +221 | 管理贴图、遮罩和视角，复用投影绘制预览和软件版 |
| `souvenirs/cabinet.py` | +223 | 双层展柜、可搜索的展品按钮、缓存与焦点返回 |
| `souvenirs/viewer.py` | +247 | 独立检视、可中断过渡、减弱动画、键鼠输入与软件回退 |
| `souvenirs/gl.py` | +148 | 管理上下文和有界贴图缓存，切换时复用顶点缓冲 |
| `souvenirs/mesh.py` | +92 | 按毫米比例构造卡片、圆弧徽章、卷边与别针 |
| `souvenirs/shaders.py` | +92 | 由视角与表面计算镭射、覆膜、金属和闪粉 |
| `collection.json` | +23 | 四件展品名称、尺寸、模型与材质参数 |
| `front.webp` | 二进制 176338 B | 图 3 下半部的票面，旋转后人物直立 |
| `back.webp` | 二进制 182260 B | 图 3 上半部的票背，打开时与图 4 一致 |
| `front-foil.png` | 二进制 7728 B | 限制正面人物与小头像的镭射强度 |
| `back-foil.png` | 二进制 7823 B | 保护背面人物、手部与小头像 |
| `photo.webp` | 二进制 152558 B | 图 2 左侧相纸，保留白边 |
| `card.webp` | 二进制 136306 B | 图 2 右侧小卡，按圆角网格贴合 |
| `badge.webp` | 二进制 49974 B | 图 1 右上角徽章，配合凸面和金属边缘 |
| `tests/test_petcore_souvenirs.py` | +188 | 设置窗搜索、键鼠、布局、返回、双面资源、网格与随角度变色 |
| `docs/INDEX.md` | +1 修改 | 登记此次报告 |
| `docs/PETCORE-LOG-INDEX.md` | +1 修改 | 记录 L230 检索入口 |
| `docs/PETCORE-LOG.md` | +6 修改 | 记录验证与边界 |
| 本报告 | +70 | 留存实验方法及实际结果 |

## 三、实现要点

检视用独立 `QOpenGLWidget`，一份顶点缓冲包含所有网格，每件首次显示时上传正背两张纹理，随后只绑定对应材质、绘制指定范围。票面 alpha 存镭射强度，人物区域衰减，角度变化驱动色带，静止时无时间输入。无可用 GL 时 QPainter 透视绘制可见面，保留视角变色、翻面及缩放。软件版的边缘、弧面和闪粉精度低于 GL。原图为用户提供的拼版，徽章可用图像仅 195 × 195。保留原有水印与署名，图 4 只作材质参考。替换高清单图时需同时对齐两个灰度遮罩。公开分发前需核实所附美术的授权范围。

## 四、性能分析

Windows 11、AMD Ryzen 7 H 255、Radeon 780M、Python 3.12.10、PySide6 6.12、OpenGL 3.3 Core、缩放 125%。本地探针按仓库规则放在 `.scratch/souvenirs/`。在仓库根设置 `$env:PYTHONPATH='.'`，用 `.venv/Scripts/python.exe .scratch/souvenirs/bench.py` 和同目录 `cycle.py` 测量。真实 CoreHost 使用隔离数据根。用展柜第一个按钮打开对话框，处理首帧事件，以 `frameSwapped` 推进视角，每帧转 0.32°，剔除前 10 个间隔。CPU 取 `process_time`，RSS 用 psutil，内存为进程工作集，含驱动开销。

| 项目 | 实测 |
|---|---|
| 检视首开 1 次，重复打开 20 次 | 首次 463.94 ms，之后中位数 116.17 ms |
| 898 × 538 逻辑像素下连续旋转 120 个帧间隔 | 均值 16.686 ms，中位数 16.684 ms，P95 17.781 ms，59.9 帧/秒 |
| 静止 2.991 秒 | 0 次交换，进程 CPU 计时增量 0.0000 秒，受计时分辨率限制 |
| 同一窗口每次切换到下一件 | 早期实现第 40 → 240 次 RSS 540.97 → 901.78 MiB，复用网格和纹理后 460.31 → 462.04 MiB |
| 20 轮开窗、遍历 4 件、关窗并投递延迟删除 | 展柜 235.71 MiB，首次进入 432.64 MiB，首次关窗 393.56 MiB，后 20 轮关窗峰值 490.14 MiB、末次 474.75 MiB |

开设置时读取一份只读小清单。进入展柜再解码图片，CPU 纹理缓存上限 8 张，几何缓存 4 项，GPU 只在检视期间分配。未添加网络请求、后台轮询、应用工作线程或运行时磁盘写入。新增窗口和 GL 调用会初始化图形运行库，进程线程数从展柜的 17 到压测后的 33。关闭后释放 GL 资源，进程工作集仍高于首次打开前。独立 `memory.py` 用 `shiboken6.isValid` 检查 60 轮中每隔 5 轮和末轮的检视窗、视图、画布、上下文均已失效。此结果不能证明所有驱动都会立即归还内存。

## 五、实机运行记录

- `$env:PYTHONPATH='.'` 后执行 `.venv/Scripts/python.exe .scratch/souvenirs/capture.py`，真实 Windows 平台输出 `windows 1.25`，独立 `Canvas` 有效。旧截图脚本仅支持 `pet`，本次直接抓取 `petcore` 的 `SettingsDialog` 与 GL 帧缓冲。
- 浅色和深色各检查 13、18 两档字号。1100 × 760 滚动范围均为 `(0,0)`，720 × 500 分别为 `(0,48)` 和 `(0,61)`，无横向溢出，四件铭牌可达。检查正视、左右倾、上下倾、票面翻转、徽章背部别针及软件回退截图。`movie.py` 采集真实帧缓冲共 381 帧，输出本地 `souvenirs.mp4`。
- `.venv/Scripts/python.exe -m petcore --check --strict --root .scratch/souvenirs/check-root` 返回 `problems: []`。本机默认数据根报告 `character.shenshen` 和 `tool.ai-browser` 重复安装，保留用户配置。
- 隔离 `APPDATA` 到 `.scratch/souvenirs/isolated-appdata` 后执行 `pwsh -NoProfile -ExecutionPolicy Bypass -File scripts/build_petcore.ps1 -OutputRoot .scratch/souvenirs/candidate`，输出 `check: menu_template=json characters=1 builtin_images=24 daily_lines=1200 strict=True`。逐一比对 8 个数据文件的 SHA-256，确认一致，包内含 OpenGL、OpenGLWidgets 的 Qt DLL、PySide 绑定及 qwebp.dll。未覆盖现有安装。未在 macOS 或 Linux 原生环境验证。

## 六、测试与验证

- `python -m pytest -q tests/test_petcore_souvenirs.py` 初次 3 项失败，分别缺少分页、贴图接口和展品。后续还复现了窄窗多余滚动 792 px 和竖屏拖动方向问题。修复后 6 项通过。
- 设置、关于、原致谢和新增纪念品测试联合执行，169 项通过。
- 在 Windows 原生和 offscreen 平台分别执行 `python -m pytest -q tests/test_petcore_souvenirs.py`，各 6 项通过。`ruff check pet/ tests/ petcore/` 和 `git diff --check` 均通过。
- 开发期间 `QT_QPA_PLATFORM=offscreen python -m pytest -q` 实测 12277 通过、24 跳过、7 失败，耗时 1485.79 秒。进程启动时已导入旧版 `Pose`，随后懒加载了编辑后的 `viewer.py`，使键盘左转调用报 `AttributeError`，旧对象缺少 `tilted`。没有以此轮结果宣称最终全量通过。
- 最终代码在新进程复跑失败项及新增测试，19 通过、6 失败。用 `git archive f464971d` 提取相同检查所需的文件到隔离目录，原版本复现相同 6 项失败，包括 `test_bundle_slim.py` 4 项、旧文案的 `test_product_copy_has_no_external_brand_reference` 和 `test_windows_build_script_keeps_its_utf8_bom`。未修改这些测试或原有用户文件。
- 重新联合运行 `test_petcore_settings*.py`、关于与致谢、纪念品、文档、架构及候选包检查，结果 `656 passed in 44.97s`。最终记录与原始日志均保存在本机 `.scratch/souvenirs/` 下。

## 七、L231 高清原画、检视窗口回收与署名

### 修改文件说明（相对分支基线的最终计数）

沿用前述相对路径。两张人物原稿由用户提供，B 站 @ZipZipPipe 为用户指定的形象来源。按原拼版配准，人物从白底分离后合成到新绘制的背景。Q 版的蓝色增强限制在头发区域。设计印记沿用参考图，底纹、英文字形与装饰有近似重绘，原图和交付预览保存在本机。最终运行时无需模型或额外字体。

| 文件 | 增删 | 用途 |
|---|---|---|
| `petcore/cli.py` | +4/−0 | 先分流独立检视窗，避免重复启动应用服务 |
| `petcore/community/data/credits.json` | +6/−0 | B 站 @lilin猫猫头 的 Deep！Seek！声音来源 |
| `petcore/community/model.py` | +1/−0 | 缺失快照时显示同一鸣谢 |
| `page_about_thanks.py` | +7/−7 | 仅在账号、身份和链接均相同时合并平台说明，保留复制目标和各平台记录 |
| `page_thanks.py` | +27/−5 | 纪念品入口、按页加载和形象来源 |
| `style.py` | +11/−1 | 检视窗和复选开关的主题、焦点、禁用状态 |
| `souvenirs/__init__.py` | +1 | 展柜包入口 |
| `souvenirs/art.py` | +246 | 共用视角、印刷层、材质遮罩和无 GL 时的开关与钻光 |
| `souvenirs/cabinet.py` | +266 | 展柜仅可见时解码缩略图，离开释放按钮、预览并停止会话 |
| `souvenirs/session.py` | +136 | 按需启动检视进程，本地管道通知选中项，断开退出，超时兜底 |
| `souvenirs/mesh.py` | +92 | 独立面、厚度与凸面金属别针 |
| `souvenirs/gl.py` | +149 | 检视进程内持有资源，按开关绑定材质 |
| `souvenirs/shaders.py` | +103 | 加入随观察方向变化的镭射膜和四角钻光，遮罩降低人物区域反光 |
| `souvenirs/viewer.py` | +301 | 自动旋转默认关，每秒 24°，拖动、隐藏时暂停。镭射默认开，仅票与徽章可切，两个选择限本次检视 |
| `collection.json` | +23 | 绑定两份签名背面和徽章遮罩 |
| `front.webp`、`back.webp` | 二进制 384202、319004 B | 重排两面 2520 × 840 票面，保留独立阅读方向 |
| `front-foil.png`、`back-foil.png` | 二进制 61852、63602 B | 依两面人物轮廓和头像分别重建镭射遮罩 |
| `photo.webp`、`photo-back.webp` | 二进制 288336、94234 B | 1120 × 1600 拍立得，暖白背面花体签名和行楷赠言 |
| `card.webp`、`card-back.webp` | 二进制 321780、83196 B | 1008 × 1584 小卡，蓝发原画与浅蓝签名背面 |
| `badge.webp`、`badge-foil.png` | 二进制 462492、51656 B | 1200 × 1200 银葱徽章与人物保护区域 |
| `ticket-thumb.webp`、`photo-thumb.webp` | 二进制 66430、34086 B | 长票和相纸的轻量展示图 |
| `card-thumb.webp`、`badge-thumb.webp` | 二进制 31862、34594 B | 小卡和徽章的轻量展示图 |
| `tests/test_petcore_about_thanks.py` | +3/−2 | 两平台一行，其他作者平台保留 |
| `tests/test_petcore_community_bundle.py` | +2 | 验证声音来源及分组 |
| `tests/test_petcore_community_store.py` | +2/−1 | 核对 18 条兜底数据，避免重复署名 |
| `tests/test_petcore_souvenirs.py` | +302 | 真实进程生命周期、图像、行楷位置、材质和旋转开关 |
| `docs/INDEX.md`、`docs/PETCORE-LOG-INDEX.md`、`docs/PETCORE-LOG.md`、本报告 | +1、+2、+12、+124 | 更新入口、日志及本轮实测结果 |

### 性能分析与实机运行记录

沿用第四节环境。源码探针从根目录执行，设置 `$env:PYTHONPATH='.'` 后使用 `.venv/Scripts/python.exe .scratch/souvenirs/lifetime.py`、`early.py`、`bench-hd.py`、`verify-hd.py`、`switches.py`。脚本、截图和录屏在 `.scratch/souvenirs/`，不随产品分发。

- 进入设置时只保留展柜入口和搜索词。进入子页才读取清单及四个缩略图。点击检视才创建进程和仅当前用户可用的 Qt 本地管道，传递展品 ID。没有外网访问和新增常驻工作线程。15 个展品数据文件共 2298221 字节。
- Windows 125% 缩放，高清贴图版 10 轮实际开关，追踪启动器和子进程。进入前主进程 RSS 223.00 MiB，打开陈列柜 227.49 MiB，10 轮结束 228.33 MiB。最后输出 `children 0 gl in parent False`，主进程高清纹理缓存为 0。系统库和 Qt 仍能保留少量工作集。另测 6 次刚打开就切走及设置窗销毁，均无遗留检视进程。
- 高清票旋转 120 个交换间隔均值 16.671 ms，P95 18.553 ms。关自动旋转静止 3.01 秒 0 次交换。最终开关实机检查中，旋转 1.6 秒约 37.27°。固定视角的票和徽章关闭镭射后帧缓冲不同，恢复后与初始相同。观察 720 × 500、1100 × 760 和 18 号字体的签名、按钮和平台行，无横向滚动。两张背面使用原请求的简体「张墨林赠」，账号沿用原有「@張墨林」。
- `python -m pytest -q` 在隔离检视进程版本上跑完，12284 通过、24 跳过、6 失败，失败均为第六节已复现的基线问题。后续高清原画、致谢、赠言和开关另跑设置、社区、致谢、架构、打包和文档 699 项通过，原生 Windows 纪念品 10 项通过。未宣称最终全量全绿。Ruff 和 `git diff --check` 通过。
- 最终 `pwsh -NoProfile -ExecutionPolicy Bypass -File scripts/build_petcore.ps1 -OutputRoot .scratch/souvenirs/HD-signed-cards` 在隔离 APPDATA 下输出 `strict=True`，15 个资源及名单共 16 份文件与源码逐字节相同。用同目录上一级的 `frozen-final.py` 实际启动打包的检视器 6 次，分两轮按 Esc、系统关闭、管道断开。6 个进程退出码均为 0。打开中位数 1089.52 ms，检视进程 RSS 中位数 261.64 MiB，触发关闭到进程退出中位数 244.82 ms。目录名中的 signed-cards 指卡背赠言，本次未对可执行文件代码签名。

## 八、推送前复验（2026-12-22）

- 独立提交 `cea7730d` 修复基线检查。`scripts/build_onedir.ps1` +1/−1 恢复 UTF-8 BOM，`tests/test_bundle_slim.py` +2 在完整夹具中补齐 Qt WebView 与 WebView2 插件。`docs/PETCORE-LOG.md`、`docs/PETCORE-V43-V44-PARITY-2026-11-05.md`、`docs/PR-REPORT-PETCORE-QT-TTS-DLC-2026-12-17.md` 各 +1/−1 调整三处历史记述，保留角色、协议入口与审查参数，原检查规则不变。
- Windows，`QT_QPA_PLATFORM=offscreen`，`python -m pytest -q` 返回 `12293 passed, 24 skipped, 19 warnings in 1569.86s`。`ruff check pet/ tests/ petcore/` 和 `git diff --cached --check` 通过。
- `python .scratch/souvenirs/load-test.py` 启动 16 个低优先级计算进程，在每轮 CPU 采样 100% 下复跑纪念品、致谢任务与两组致谢面板测试，三轮各 29 通过，耗时 10.44、9.92 和 9.42 秒。
