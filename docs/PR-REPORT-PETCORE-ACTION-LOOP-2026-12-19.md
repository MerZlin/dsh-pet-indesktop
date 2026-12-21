# 桌宠动画分段循环试行版 · 2026-12-19

基线 `bfdd098f`，分支 `feat/petcore-vpet-architecture`。构建包含工作区原有的 DLC 安装、设置页等改动，本次未改写这些文件。见 [文档索引](INDEX.md) 与 [开发记录 L222](PETCORE-LOG.md)。

## 一、核心特性

工作状态由已有 `notify_agent_state` 推送。开始时只拿一次电脑，运行中回绕打字段，结束时从指定帧收尾。若在开场就结束，先拿出电脑再收起。收尾时重新开始可以直接回到循环段。手动点播仍可从头播到尾，禁用的动画不参与自动选择。

抛掷状态由现有 `MotionController` 决定。普通抛掷停稳前保持悬空，碰撞后用三颗星表现眩晕，反弹时不重置星星。探头击飞仍沿用原有待机素材限制，低速接触不再立即回正。停稳时物理接管立刻解除，画面和命中区域按同一曲线用 360 ms 回正。星星不进入输入遮罩。

| 已校准素材 | 总帧数 | 循环段（从零起，含两端） | 收尾首帧 |
|---|---:|---:|---:|
| 随包写代码 | 241 | 41–187 | 188 |
| 随包悬空 | 241 | 34–187 | 203 |
| 12 fps 写代码精灵表 | 120 | 36–77 | 78 |
| 12 fps 悬空精灵表 | 120 | 34–89 | 90 |
| 12 fps 工作加班精灵表 | 360 | 52–179 | 316 |

随包素材按帧序列代号匹配。精灵表按名称、尺寸、网格、帧数及帧率匹配。其他素材、关闭帧序列时的直接 WebM 和旧式单文件动画保留原有播放路径。未修改源视频、配置结构、安装脚本或用户数据。

## 二、修改文件说明

增删按本轮 `git diff --numstat` 增量计，新增文件用 `git diff --no-index --numstat` 计。不含先前已有的三份文档改动。无删除文件。

| 文件 | 增删 | 原因和处理 |
|---|---:|---|
| `petcore/engine/action_loop.py`（新增） | +45/−0 | 记录 5 组切点，用纯函数判断是否回绕、收尾或继续。 |
| `petcore/ui/pet_window.py` | +70/−7 | 接工作与抛掷状态，在绘制前拦截越界帧，收尾后恢复行为链。 |
| `petcore/ui/motion.py` | +5/−1 | 碰边和撞岛触发眩晕，保持物理轨迹不变。 |
| `petcore/ui/effects.py` | +71/−4 | 复用效果定时器绘制星星、沿最短弧回正，避免突然转向。 |
| `petcore/media/sheet_clip.py` | +22/−4 | 原图解码预算兼容 360 帧 WebP，缩放对齐网格，防止末行累积偏移。 |
| `tests/test_petcore_work_animations.py` | +139/−0 | 用真实 Qt 解码和帧信号覆盖回绕、短任务、恢复、落地、禁播与精灵表切点。 |
| `tests/test_petcore_media_webp.py` | +20/−0 | 校验第 45 行最后一格和解码预算。 |
| `docs/INDEX.md` | +2/−0 | 登记本报告。 |
| `docs/PETCORE-LOG.md` | +6/−0 | 追加 L222 及验收边界。 |
| `docs/PETCORE-LOG-INDEX.md` | +1/−0 | 增加 L222 查找入口。 |
| 本报告（新增） | +60/−0 | 保存测量值、复验命令、安装包信息。 |

## 三、性能分析

Windows 11 26200 x64，Python 3.12.10，PySide6 6.12.0。仓库根设 `PYTHONPATH=.`、`QT_QPA_PLATFORM=windows`，执行 `.venv/Scripts/python tmp/looptrial/live.py`。`perf_counter_ns` 单次计时，真实 Qt 窗口和本地帧序列，窗口置 `WA_DontShowOnScreen`，无网络请求。探针和日志保留在本地交付目录 `evidence/`。

| 路径 | 样本 | 中位数 | P95 |
|---|---:|---:|---:|
| 循环内普通帧判断 | 20,000 | 0.2 µs | 0.4 µs |
| 写代码回绕，包括同步取帧及像素转换 | 60 | 2.321 ms | 3.215 ms |
| 未触发星星的绘制入口 | 10,000 | 0.2 µs | 0.3 µs |
| 640×360 离屏绘制三颗星 | 1,000 | 82.65 µs | 129.2 µs |

每宠增加分段引用、释放标志、角度与两个时间值。没有随圈数增长的历史记录，也不缓存额外完整动画。复用原有计时器、预取线程和 LRU。未新增线程、网络、磁盘写入或系统级轮询。回绕或释放调用 `jumpToFrame`，帧序列同步读取一张 WebP，正常速度写代码约每 6.2 秒一次，精灵表在内存切帧。星星在碰撞到回正期间使用现有 16 ms 节拍。

扩展包「工作加班」原图 5120×16200，Qt 默认 256 MiB 读取失败。一次冷读对照中，备用解码器 1.470 s、进程峰值 1368.2 MiB，最终 Qt 路径 0.659 s、进程峰值 742.9 MiB，缩小后整表占 31,648,320 字节。进程峰值包含先前的窗口和素材，不能视为常驻增量。仅 8×45 对应大小 WebP 且默认上限为 256 MiB 时同步读取临时放宽到 320 MiB，`finally` 恢复，实测 `cap restored 256`。该上限是进程级，重叠解码也可能短暂看到它。大表首次同步加载仍可能卡顿，未额外安排预加载线程。

## 四、实机运行记录

1. 改动前 `.venv/Scripts/python -m pytest -q tests/test_petcore_work_animations.py` 得 `4 failed, 5 passed`，含碰边 90° 立即变成 0°。扩展表补测先得 `2 failed, 10 passed`。最终 `QT_QPA_PLATFORM=offscreen` 下对 `tests/test_petcore_` 前缀的 `work_animations / media_webp / playback / interaction / architecture / p4_fixes / p5` 七个文件连续运行三遍，每遍 `123 passed`，用时 12.26、11.02、12.01 秒。与全仓测试并发运行，未单独施加满载。`.venv/Scripts/ruff check pet/ tests/ petcore/` 通过。
2. `.venv/Scripts/python tmp/looptrial/realtime.py` 从 `CoreHost.notify_agent_state` 发工作与完成事件。原速实机记录为 `0.00s → 0`、`1.72s → 41`、`7.85s → 187`、`7.90s → 41`、`14.03s → 187`、`14.07s → 41`、`14.08s → 188`、`16.26s → 240`、`natural idle complete 16.3 wraps 2`。未调用真实付费模型。GPT 动作包输出 `gpt wrap 36 / gpt exit 78 / gpt flight 34 / gpt landing 90`，360 帧大表输出 `sheet wrap 52 / sheet tail 316`。
3. `live.py` 使用真实物理计时、6 倍素材速度使单次抛掷越过多个循环点，得到 `impact seen True`、`flight elapsed 6.2`、`landing 203`、`rest idle angle 0.0 max frame 240`。`comparison.png` 和 `comparison.gif` 取自新旧 Qt 绘制帧，按关键时刻编排，动图打字快放、回正慢放。未验证其它操作系统。
4. 本机已有两处扩展目录，首次严格自检报告 `character.shenshen`、`tool.ai-browser` 重复。仅对构建子进程将 `APPDATA` 指向 `tmp/looptrial/clean-user`，用本机已有开发证书运行 `pwsh -NoProfile -File scripts/build_petcore.ps1 -Clean -Installer -OutputRoot artifacts/animation-loop-2026-12-19 -SignThumbprint <本机开发证书指纹>`。输出 `check: menu_template=json characters=1 builtin_images=24 daily_lines=1200 strict=True`，`strict.problems=[]`。Inno 输出 `Successful compile (128.641 sec)`，安装包 `dsh-pet-core-setup.exe` 共 356,165,824 字节，SHA-256 为 `E91BF386C3916E4A9CB2E632E3CD34F4185D529260AE5ED362BB61D36B1FF24D`。签名本机 `Valid`，其它机器可能不信任。未安装或覆盖用户现有版本。
5. `python -m pytest -q` 运行到 74% 时在 `test_quick_chat.py:59` 的 `app.processEvents()` 发生 Windows 访问异常，退出码 −1073741819。自 `test_process_service_identity.py` 起分四批复验，共 3085 passed、5 skipped，含快捷聊天 9 passed。单进程崩溃原因仍未查明。此前 6 项失败已单独复现，其中 4 项为 `slim_bundle` 测试样本缺 Qt6WebView 和 webview2 插件，1 项为旧文档品牌文案，1 项为 `build_onedir.ps1` 缺 BOM。试行包核查两个实际 DLL 均存在，另一个全新目录中复验 `--check --strict` 退出码 0。文档门禁 449 passed。
