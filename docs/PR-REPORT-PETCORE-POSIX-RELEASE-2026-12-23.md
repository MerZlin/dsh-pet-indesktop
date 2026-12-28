# petcore 5.0 跨平台扩展与桌宠复位验收

基线 `df45e43f`，分支 `feat/petcore-vpet-architecture`，2026-12-23。首轮 56 个文件，累计 66 个文件，含新增资源和本报告。交付以[第七轮验收](#delivery)为准。参见[平台说明](PETCORE-POSIX.md)、[开发日志](PETCORE-LOG.md#l232)和[十一月 Mac 基线](PR-REPORT-PETCORE-MACOS-2026-11-08.md)。

## 一、核心特性

托盘及设置都能复位主宠。从子宠设置执行也只移动主宠。复位会显示主宠，把身体中心对齐到主显示器可用区域中心并保存位置。其他设置的预览仍可取消。

POSIX 构建附带 14 个扩展。扩展管理可以停用和恢复，用户数据单独保存。Linux 和 macOS 增加媒体控制、网页嵌入、全屏识别及肥鱼 Bongo Cat。可搜索的「平台使用说明」列出平台依赖和降级方式。

## 二、修改文件说明

对照 `git diff --numstat df45e43f` 统计。新增文件按实际行数统计，压缩素材按字节统计。没有删除文件。

| 文件 | 增删 | 原因与内容 |
| --- | --- | --- |
| `.github/workflows/petcore-posix-candidate.yml` | +4/−2 | 专用分支触发只读候选任务，安装图形与媒体运行库，不上传正式版本。 |
| `README.md` | +10/−4 | 列出多宠找回入口、平台扩展和验收范围。 |
| `docs/INDEX.md` | +1/−0 | 登记本报告便于复查。 |
| `docs/PETCORE-LOG-INDEX.md` | +1/−0 | 登记 L232。 |
| `docs/PETCORE-LOG.md` | +7/−0 | 记录本批行为变化、验证和边界。 |
| `docs/PETCORE-POSIX.md` | +22/−1 | 说明只读包、授权规则、平台依赖和肥鱼素材来源。 |
| `docs/PR-REPORT-PETCORE-POSIX-RELEASE-2026-12-23.md` | 新增 +126/−0 | 新增本报告，记录命令、数据及尚未覆盖的环境。 |
| `examples/petcore-mods/media.music/host/desktop_media.py` | +134/−0 | 在音乐采样线程读取 MPRIS 元数据或调用固定的系统自动化脚本，控制目标播放器。 |
| `examples/petcore-mods/media.music/host/now_playing.py` | +40/−1 | 按系统选择会话与控制命令，沿用播放器筛选和错误反馈。 |
| `examples/petcore-mods/media.music/host/settings_page.py` | +7/−4 | 说明播放器兼容范围与自动化授权。 |
| `examples/petcore-mods/tool.ai-browser/host/engine.py` | +8/−14 | 按 Qt 后端选择网页引擎，支持 macOS 系统 WebKit。 |
| `examples/petcore-mods/tool.ai-browser/host/settings_page.py` | +3/−1 | 按平台显示内嵌网页可用性及依赖。 |
| `examples/petcore-mods/tool.ai-browser/host/web_pane.py` | +3/−2 | 兼容 WebView 和 WebEngine 的视图容器与页面生命周期。 |
| `packaging/posix-mods/fun.bongo-feiyu/LICENSE` | +45/−0 | 保留肥鱼发行包许可。 |
| `packaging/posix-mods/fun.bongo-feiyu/THIRD_PARTY_NOTICES.md` | +604/−0 | 保留原有素材和第三方组件声明。 |
| `packaging/posix-mods/fun.bongo-feiyu/host/__init__.py` | +282/−0 | 肥鱼 Qt 窗口、设置贡献、按键动作、统计持久化及关闭释放。 |
| `packaging/posix-mods/fun.bongo-feiyu/host/rig.py` | +167/−0 | 解算手臂、袖子和图层顺序，按需读取换装贴图。 |
| `packaging/posix-mods/fun.bongo-feiyu/mod.json` | +19/−0 | 声明肥鱼扩展身份和入口，沿用版本 1.9.4。 |
| `packaging/posix-mods/fun.bongo-feiyu/wardrobe.zip` | +-/−- | 从原包独立预览提取 742 张图层和绘制参数，避免引入 Windows 程序。 |
| `petcore/mods/install.py` | +5/−0 | 安装和卸载前拒绝写只读应用包，防止破坏签名与清单。 |
| `petcore/mods/loader.py` | +8/−1 | 保留已授权用户目录内更高的功能扩展版本，禁止继承随包信任。 |
| `petcore/paths.py` | +2/−1 | 把 Linux 安装目录的 mods 纳入只读范围。 |
| `petcore/platform/bundle.py` | +35/−0 | 限定 14 个随包 ID，严格检查信任标记、清单和文件摘要。 |
| `petcore/platform/desktop.py` | +3/−0 | 将平台全屏能力纳入统一诊断。 |
| `petcore/platform/fullscreen.py` | +11/−5 | 桌宠和灵动岛共用系统分发和失败回退。 |
| `petcore/platform/posix_fullscreen.py` | +168/−0 | 读取 X11 全屏标志及 Quartz 屏幕与窗口范围，忽略屏外工具栏。 |
| `petcore/ui/app.py` | +40/−0 | 托盘和设置调用同一主宠命令，只合并保存几何字段。保护只读扩展，退出前关闭聊天。 |
| `petcore/ui/chat/controller.py` | +6/−0 | 显式关闭可复用聊天窗口，避免关闭事件阻塞退出。 |
| `petcore/ui/pet_window.py` | +23/−0 | 中止运动、拖动和探头，按身体中心对齐主屏可用区域。 |
| `petcore/ui/ports.py` | +17/−1 | macOS 静音时以音频缓冲接收真实解码帧，恢复有声时接回输出设备。 |
| `petcore/ui/settings/dialog.py` | +9/−0 | 把即时复位写入取消基线，避免取消撤销位置。 |
| `petcore/ui/settings/page_about.py` | +18/−0 | 提供可搜索、按系统展示的平台说明。 |
| `petcore/ui/settings/page_about_thanks.py` | +2/−2 | 首轮刷新使用未初始化标记，短开机时间不再误触冷却。 |
| `petcore/ui/settings/page_api.py` | +30/−6 | 小窗口将服务列表与编辑表单改为纵排。 |
| `petcore/ui/settings/page_dlc.py` | +1/−1 | 把第三个操作按钮换行，避免窄窗溢出。 |
| `petcore/ui/settings/page_extensions.py` | +4/−4 | 收紧导航与内容间隔，按实际边距计算导航宽度。 |
| `petcore/ui/settings/page_mods.py` | +21/−5 | 角色选择器保留完整模型，随包扩展仅允许切换启用状态并显示实际状态。 |
| `petcore/ui/settings/pages_core.py` | +26/−5 | 设置增加主宠复位和全屏说明，常规页窄行改用整行布局。 |
| `petcore/ui/settings/souvenirs/gl.py` | +2/−6 | 复用检视进程的上下文参数，避免 Cocoa 合成黑屏。 |
| `petcore/ui/settings/souvenirs/session.py` | +20/−0 | 在创建独立检视应用前设定 Core Profile 和多重采样。 |
| `petcore/ui/settings/style.py` | +1/−1 | 导航文本边距与宽度计算一致，避免大字号裁切。 |
| `scripts/build_petcore_posix.py` | +50/−2 | 收集网页和总线依赖，分发只读扩展并验证，避免打入旧 C++ 运行库。 |
| `tests/test_petcore_about_thanks.py` | +17/−0 | 覆盖系统刚启动时首次刷新。 |
| `tests/test_petcore_ai_browser_mod.py` | +7/−0 | 校验平台网页后端选择。 |
| `tests/test_petcore_extensions_geometry.py` | +4/−3 | 校验两个窄窗高度下角色选择与按钮可达。 |
| `tests/test_petcore_fullscreen_hide.py` | +29/−6 | 校验全屏能力、平台路由和屏外窗口过滤。 |
| `tests/test_petcore_music_sources.py` | +18/−0 | 校验非 Windows 播放器筛选、采样、控制。 |
| `tests/test_petcore_native_desktop.py` | +31/−3 | 跨进程接收端以实际显示和指针送达同步，初始化动画并在释放拖动后恢复测试图案。 |
| `tests/test_petcore_posix_dlc.py` | +130/−0 | 验证信任、篡改拒绝、用户更新优先级、只读保护和 18 种换装组合。 |
| `tests/test_petcore_posix_packaging.py` | +21/−0 | 校验系统 C++ 库处理及候选流程只读权限。 |
| `tests/test_petcore_posix_settings.py` | +43/−0 | 校验窄窗重排及平台说明搜索结果。 |
| `tests/test_petcore_recenter.py` | +80/−0 | 双宠三入口、异屏坐标、隐藏恢复、位置持久化与取消隔离。 |
| `tests/test_petcore_reminder_ports.py` | +30/−0 | 校验静音缓冲输出与硬件输出切换。 |
| `tests/test_petcore_souvenirs.py` | +23/−1 | 校验独立检视格式和真实 Qt 键盘聚焦。 |
| `tests/test_petcore_tray.py` | +27/−0 | 真进程验证存在可复用聊天窗时能正常退出。 |
| `tests/test_petcore_work_animations.py` | +2/−2 | 按状态变化等待跨平台菜单事件回调，保留原帧号断言。 |

## 三、实现要点

- 仅在明确点击复位后取消拖动、抛掷、运动和边缘探头。主屏可位于负坐标。位置更新在配置写锁内重读磁盘，仅写几何字段。保留原有右下角操作和多屏开关。
- 逐包信任仅适用于安装目录。随包清单由固定 ID 生成，拒绝链接和 Windows 可执行文件。用户导入包剥离信任标记。用户在数据目录安装更高版本并明确允许功能扩展后可以使用它。停用按 ID 保存。只读包拒绝安装覆盖或直接删除，防止破坏签名与完整性检查。
- 扩展依旧通过宿主加载。音乐工作线程读取系统播放器，网页沿用 Qt 平台引擎。X11 读取活动窗口的 EWMH 标志。Quartz 过滤屏外工具栏，不采集窗体内容。独立纪念品进程在 QApplication 创建前设定 OpenGL 格式，聊天窗在显式退出前先行关闭。

## 四、性能分析

本机临时测量脚本 `.scratch/posix-release/bench.py`。Windows 11 26300、Python 3.12.10、Qt 6.12.0，使用 `PYTHONPATH=.` 和平台 `windows`。Ubuntu 24.04 VMware 客机 4 vCPU、Python 3.12.3、Qt 6.11.3，通过 `QT_QPA_PLATFORM=xcb python ../bench.py '../install-f/肥鱼 桌宠/dsh-pet-core/mods'` 测量。使用真实宿主和临时用户目录。预热后用 `perf_counter_ns` 逐次计时。复位包含位置落盘。Bongo 单帧包含 `step()` 和窗口 `grab()`，比实际刷新多一次截图。进程 CPU 以单核为 100%，各阶段用 Qt 事件循环采 2 秒。下表为最终 Linux 候选验收样本和 Windows 对照样本。

| 项目 | Windows | Ubuntu |
| --- | --- | --- |
| 复位 100 次，中位数 / P95 | 3.776 / 5.608 ms | 1.663 / 3.266 ms |
| 全屏探针 100 次，中位数 / P95 | 沿用原实现 | 1.357 / 2.455 ms |
| 完整性检查 15 次，中位数 / P95 | 未使用 | 99.601 / 109.626 ms |
| Bongo 首次打开至处理事件，1 次 | 83.11 ms | 22.86 ms |
| Bongo 绘制与截图 100 次，中位数 / P95 | 1.836 / 2.593 ms | 8.050 / 10.921 ms |
| 打开前 / 显示中 / 关闭后 CPU | 0.78% / 7.84% / 0.00% | 0.00% / 31.92% / 0.00% |
| 打开前 / 显示中 / 首次关闭 RSS | 101.40 / 109.13 / 107.15 MiB | 168.25 / 171.38 / 171.32 MiB |
| 此后 10 次开关，关闭后 RSS 最小至最大 | 107.64 到 107.64 MiB | 171.35 到 171.35 MiB |

复位闲置时无计时器、网络或工作线程，点击后有配置锁和磁盘读写。Bongo 仅显示时启动 33 ms 计时器，并按需读取图层。打开前与显示中各 14 个进程线程。关闭后停止绘制，保留少量 Qt 和分配器缓存，短样本没有逐轮增长。扩展校验在构建和 `--check` 路径读取磁盘。开启全屏检测后沿用既有轮询，增加 XCB 或 Quartz 系统调用。播放器采样使用既有工作线程，Linux 查询 D-Bus 并按播放器启动 `busctl`，Mac 运行固定系统脚本。网页引擎可能创建辅助进程，联网取决于用户打开的站点与服务配置。没有长期内存结论。

## 五、实机运行记录

使用 VMware Workstation 的 Ubuntu 24.04 GNOME Wayland + XWayland 和 Intel macOS 15.8.2 Cocoa。命令在隔离的配置目录运行，真实安装验收用临时探针调用宿主菜单和设置按钮，探针未放入分发包。原始日志及截图在工作区 `.scratch/posix-release/{linux,mac}/evidence/`。

| 验收对象 | 观察结果 |
| --- | --- |
| 主宠复位 | 托盘输出 `recenter [True, 673, 416, 673, 416]`。主宠和子宠设置分别输出 `[True, 673, 416, True]`，最后一项表示子宠坐标未变。取消设置后读回磁盘坐标，未保存其他设置预览。 |
| Linux 安装与升级 | Ubuntu 22.04 用户空间内执行 `python scripts/build_petcore_posix.py --output /build/f` 并复用 Fcitx 编译缓存。Ubuntu 24.04 在 `肥鱼 桌宠` 路径解压并执行 `python install.py`。旧包升级输出 `settings retained`、`install and upgrade pass`，旅行仍停用，缩放 1.47，中文存档保留。随包卸载按钮禁用，停用按钮可用。 |
| 文件和 OCR | 两台客机在完整进程内读取中文文件，用本地模型从生成的清晰图片识别 `HELLO 123`。未据此推断所有截图和 PDF 的识别精度。 |
| 音乐 | Ubuntu 上运行 GStreamer 测试播放器并注册真实 MPRIS 会话。读取 `Petcore VM track`、歌手和播放进度。切歌返回成功并读到 `Next title`。另测暂停和停止。首次安装验证超出播放器的 40 秒生存期，延长测试播放器生命周期并对曲名及控制结果加入断言，复测输出 `all assertions passed`。Mac 无播放器时返回空会话，未在用户音乐库或 Spotify 账户上验证自动化权限。 |
| 网页、肥鱼、聊天、旅行、待办、节日和占卜 | 两端实际打开多个窗口。WebEngine / WebKit 加载本地测试页后状态为「就绪」。肥鱼九套换装配两种模式，按键改变画面。聊天窗复用时原进程退出超过 100 秒，修复后 Mac 完整应用输出 `aboutToQuit`、`quit returned`、`result 0`。Linux 四轮开关 DLC 设置后带窗退出 `result 0`。 |
| 全屏及纪念品 | 两端桌面窗口均测到普通、全屏、普通。Mac 先前只读到黑色显示区域，修复后在 VMware 控制台检查票面、F、R、Home、Esc。Mac 虚拟声卡异常时 `afplay` 也有超时，重启后恢复。静音改走解码缓冲后 10 项通过。 |
| Agent、QQ、天气、语音报时和 API | 在两套系统分别运行 `python -m pytest -q tests/test_petcore_{agent_mod,agent_state_wiring,ai_agent_native,api_chat,api_presets,chime_mod,ocr_mod,qq_mod,qq_settings,speech_local,weather_mod,webhook}.py`，各 242 项通过。受控数据及本地服务覆盖业务分支，没有向真实 QQ 联系人发送消息或使用用户的付费模型。 |

## 六、测试与验证

先红后绿。复位入口缺失 3 项失败。原生 Cocoa 聊天退出失败，短开机刷新和检视格式共 2 项失败。只读与升级选择 3 项失败。修正后扩展、打包和复位组合 49 项通过。Ubuntu 原生穿透测试曾首击丢失，XQueryPointer 和窗口树显示接收端仍在重新挂接。改为等待窗口实际显示及真实指针到达后，双宠和跨进程输入组合连续三轮各 4 通过、2 个平台跳过。窄窗内层横向滚动从 3 px 降至 0 px，视口 234 px、内容最小宽度 231 px，原生布局 23 项通过。

Mac Intel 客机 `python -m pytest -q tests/test_petcore_*.py` 得到 3651 通过、18 跳过，原生组合 123 通过、1 跳过。随后调整的只读包和窄窗逻辑另做回归。Mac 客机 `uname -m` 为 `x86_64`，本机不能对 Apple Silicon 应用做实机安装认证。

Windows 首轮发现工作流测试的文案守卫失败。保持守卫并调整测试后通过。仅在父进程传 `-X utf8` 时有 3 项子进程中文输出解码失败，设置 `PYTHONUTF8=1` 后相关 34 项通过。Ruff 扫描工作目录发现历史未跟踪 `artifacts/` 内 103 项错误，未修改生成物。项目源代码检查与全量结果分开记录。


### 最终候选复核

Ubuntu 源码 `python -m pytest -q tests/test_petcore_*.py` 共 3656 通过、18 跳过，447.97 秒。原生 xcb 组合 139 通过、2 跳过，104.81 秒。Ubuntu 22.04 构建使用 Python 3.12.16 和 Qt 6.11.3，原生审计 603 个 ELF 文件，无错误。更新后首次打开日志中 `restore=2294ms`、`features=665ms`。Ubuntu 24.04.5 在独立目录对上一版与最终包各执行 `./dsh-pet-core --root "$TEST_ROOT" --check --strict --out check.json`，均返回 0，14 项中仅预先停用的旅行未启用。真实安装版完整交互输出 `all assertions passed`，快速退出返回 0。

`dsh-pet-core-0.5.0-linux-x86_64.tar.gz` 共 580630255 字节。SHA256 为 `e6029df32352ff766748b237fc27a09049461d6f59eb621d6cd39224f1363260`，传回宿主机后再次校验一致。未把安装包或用户数据提交到源码树。

Intel Mac 最终增量复测 50 通过，随后用 `python -m pytest -q tests/test_petcore_*.py` 再跑完整源码，3656 通过、18 跳过，用时 370.75 秒。Windows 11 在 `PYTHONUTF8=1`、`QT_QPA_PLATFORM=offscreen` 下执行 `python -m pytest -q --tb=short`，12319 通过、24 跳过、19 条警告，用时 1653.34 秒。`python .scratch/posix-release/load-test.py` 以 16 个低优先级计算进程压测，每轮开始时测得 CPU 100%，三轮均 172 通过，耗时 72.35、45.00、44.71 秒。覆盖纪念品、致谢、复位、托盘、音频端口、全屏、扩展与设置几何、音乐和工作动画。`ruff check . --exclude artifacts` 和 `git diff --cached --check` 通过。

## 第二轮，托管运行器差异（2026-12-23）

[首轮三平台验证](https://github.com/MerZlin/dsh-pet-indesktop/actions/runs/51146548575)中 Windows 通过，macOS 失败 5 项，Ubuntu 失败 3 项。macOS 上诊断文字实测 86 px，换行高度需要 90 px。三个 Windows x64 安装测试采用了运行器的 arm64 架构。真实回环服务在 12 秒时仍处于 starting，日志为空。Ubuntu 三项涉及中文折行、气泡宽度和翻译按钮像素，候选工作流未安装主工作流所用的中文字体。

| 文件 | 相对 e5524e80 增删 | 调整 |
| --- | --- | --- |
| `.github/workflows/petcore-posix-candidate.yml` | +1/−1 | 验证镜像安装 `fonts-noto-cjk`，让中文布局和截图测试获得字形。 |
| `petcore/ui/settings/page_about.py` | +12/−2 | 诊断文本按实际宽度更新换行所需最小高度。 |
| `tests/test_petcore_desktop_shell.py` | +5/−0 | 验证宽窄回切时所需高度。 |
| `tests/test_petcore_local_llm_service.py` | +13/−5 | 本地测试服务器直接绑定回环地址，排除主机名反向解析等待，使用事件和完整启动预算，失败时也清理子进程。 |
| `tests/test_petcore_posix_packaging.py` | +1/−0 | 约束验证阶段提供中文字体。 |
| `tests/test_petcore_update.py` | +2/−0 | Windows x64 模拟环境显式选择对应架构。 |
| `tests/test_petcore_update_anchor.py` | +1/−0 | 模拟重启前后保持相同的目标架构。 |
| `docs/PETCORE-LOG.md` | +6/−0 | 记录 L233 的运行器差异和回归。 |
| `docs/PETCORE-LOG-INDEX.md` | +1/−0 | 登记 L233。 |
| 本报告 | +21/−0 | 追加失败证据、修正和复测。 |

Windows 11、Qt 6.12.0 原生窗口用 `python .scratch/posix-release/diagnostic_perf.py` 切换页面宽度 450 和 720 px。10 次预热后测 100 次，含 Qt 消息处理的中位 10.90 ms，P95 为 13.65 ms，进程 RSS 从 82759680 变成 82837504 字节。两种宽度下文字实际高度和换行所需高度均为 96 px。只有标签尺寸改变才计算，不新增轮询、文件、线程或网络。新增两项本地回归先失败，再执行桌面、打包、本地服务、更新与设置组合，57 项通过。

`python .scratch/posix-release/parallel.py` 以 pytest 收集顺序把 650 个文件分成五组，收集与执行均为 12345 项，12321 通过、24 跳过。`python .scratch/posix-release/hosted-pressure.py` 满载三次各 57 通过，CPU 采样均 100%。

## 第三轮，中文菜单行高（2026-12-23）

[第二次运行](https://github.com/MerZlin/dsh-pet-indesktop/actions/runs/51150359976)的 Windows、Apple Silicon 和原有三项 Ubuntu 中文测试通过。Ubuntu 新暴露的菜单行高为 24 px，预期为 25 px。相对 `080e9ab5` 调整 `petcore/ui/menu_style.py` +9/−3，计算实际中文字形高度并保留原有图标与文字边距下限。`tests/test_petcore_menu.py` +8/−3 检查 13、18、32 px 三档字体。`docs/PETCORE-LOG.md` +6/−0、`docs/PETCORE-LOG-INDEX.md` +1/−0 记录 L234，本报告 +7/−0 追加复核。

`python .scratch/posix-release/menu-bench.py` 在原生 Windows 上测得微软雅黑字高 17 px，行高保持 24 px。Ubuntu 客机 `QT_QPA_PLATFORM=offscreen python ../menu-bench.py` 实测 Noto Sans CJK SC 字高 19 px，行高 25 px。分别预热 100 次、测量 10000 次样式生成，Windows 中位 6.9 µs、P95 11.2 µs、RSS 增加 671744 字节，Ubuntu 中位 30.7 µs、P95 74.0 µs、RSS 增加 446464 字节。按需生成样式，未增加轮询、文件、网络或线程。Ubuntu 菜单、托盘和诊断 48 项通过。

Windows `menu-parallel.py` 的五组 pytest 退出码均为 0。临时汇总脚本的结果文件名不匹配，复查五份本轮 XML，收集及执行均为 12345 项，12321 通过，24 跳过。`menu-pressure.py` 在 16 个低优先级负载进程下复跑三轮，CPU 采样 100%，每轮 41 项通过。

## 第四轮，Apple Silicon 构建审计（2026-12-23）

[第三次验证](https://github.com/MerZlin/dsh-pet-indesktop/actions/runs/51153929432)三个系统的 XML 全部零失败。Mac 和 Ubuntu 各 4174 项离屏通过，原生分别 2 项和 1 项通过。Windows 4186 项离屏和 14 项原生通过。Mac 的 `codesign --verify --deep --strict` 返回 `valid on disk`，后续最低系统版本审计失败。原始诊断文件未被工作流保留。本地构造同时含 14.4 部署目标和 1167.3 链接器版本的记录，原解析实测返回两个值。提取逻辑修复后仅返回 14.4，仍拒绝最低要求 15.0 或无部署信息的二进制。

对照 `38ab38bd`，`scripts/build_petcore_posix.py` +17/−3 仅按对应字段解析并明确输出错误，`tests/test_petcore_posix_packaging.py` +34/−0 覆盖两种加载命令与缺失目标。`.github/workflows/petcore-posix-candidate.yml` +19/−0 增加解压后运行和启动前后验签，失败时保留诊断。`packaging/petcore-posix-constraints.txt` +2/−0 避免选择需要 Mac 15 的 OpenCV。`docs/PETCORE-LOG.md` +6/−0、`docs/PETCORE-LOG-INDEX.md` +1/−0 记录 L235。本报告本轮 +8/−0，第三轮按实际差异亦为 +8/−0。

`pip download --only-binary=:all: --no-deps --platform macosx_14_4_arm64 --python-version 3.12 opencv-python-headless` 确认 5.0.0.93 含兼容二进制。本机 `mac-wheel-probe.py` 读取 100 个 Mach-O 目标，75 个最低 13.0，25 个最低 11.0。仅改变构建过程，不增加应用运行时定时器、线程或网络调用。`audit-parallel.py` 五组 12322 通过、24 跳过，实测 341.12、284.98、262.66、262.11、262.26 秒。`audit-pressure.py` CPU 100% 三轮各 25 项通过。

## 第五轮，兼容 14.4 的 Apple Silicon 绑定（2026-12-23）

[第四次验证](https://github.com/MerZlin/dsh-pet-indesktop/actions/runs/51158299399)通过三端测试。保存的 Mac 审计显示 292 个原生文件中 15 个 Qt Python 绑定实际最低要求 26.0。用 `pip download --platform macosx_14_4_arm64 --only-binary=:all: --no-deps` 下载官方 wheel，`qt-scan.py` 逐个解析 arm64 加载命令。6.12.0 和 6.12.1 的 Shiboken 均要求 26.0，6.10.2 至 6.11.3 的已测版本要求 15.0。6.9.3 的 Essentials、Addons 与 Shiboken 中检查的 237 个 `.so` 和 `.dylib` 目标均为 12.0。保留应用 14.4 下限。

相对 `69021d65`，`packaging/petcore-posix-constraints.txt` +3/−1 按 CPU 区分 Qt，`scripts/build_petcore_posix.py` +11/−8 收集原生 WebKit 和 QML 插件，`tests/test_petcore_posix_packaging.py` +14/−3 校验新版本及素材。`examples/petcore-mods/tool.ai-browser/host/` 下 `WebKit.qml` 新增 16 行负责网页状态，`webkit.py` 新增 46 行适配导航和停止，`web_pane.py` +26/−28 根据接口选择视图。`scripts/smoke_petcore_webkit.py` 新增 78 行，用临时数据目录打开本地页面，`.github/workflows/petcore-posix-candidate.yml` +1/−0 在解压应用执行。`README.md`、`docs/PETCORE-POSIX.md` 各 +1/−1 同步说明，日志 +6/−0、索引 +1/−0 登记 L236，本报告 +8/−0。

两项打包测试先失败。打包与网页组合 110 通过。Windows 隔离加载 Qt 6.9.3，相关 121 通过。`.scratch/posix-release/web-probe.py` 在该版本实际加载本地 HTML，单次从构造至加载完成 2.05 秒，事件依次为 Started、Succeeded。引擎仅在创建站点视图时载入，复用已有站点缓存，应用不添加常驻线程和轮询。CI 探针在测试期间使用 100 ms 定时器。五组全量 12323 通过、24 跳过。三轮满载各 47 项通过。

## 第六轮，安装后的网页测试（2026-12-23）

[第五次验证](https://github.com/MerZlin/dsh-pet-indesktop/actions/runs/51163743937)的 Mac 归档已通过原生审计和解压后严格检查。原网页探针等待 100 秒超时。Windows 完整应用中访问文件地址得到 `COREWEBVIEW2_WEB_ERROR_STATUS_UNKNOWN`，不能据此判断 Mac 同因。改为只监听本机 127.0.0.1 动态端口并等待窗口实际显示，验证请求命中、页面状态、URL 和退出。`python .scratch/posix-release/check_local_smoke.py` 在 Windows Qt 6.12.0 完整源码宿主中得到 `GET /probe.html HTTP/1.1` 200，状态进入「就绪」，退出 0，单次全程 6.45 秒。

相对 `6d65993a`，`scripts/smoke_petcore_webkit.py` +79/−12 增加阶段记录、循环地址服务及超时栈，`.github/workflows/petcore-posix-candidate.yml` +4/−0 让失败诊断保留归档与审计文件。开发日志 +6/−0、索引 +1/−0 和本报告 +8/−0 记录本轮。测试服务只在 CI 端短时启动一个线程和一个本地监听端口，不进入分发应用，应用运行时新增线程为 0。

五组全量收集和执行均为 12347 项，其中 12323 通过、24 跳过。CPU 100% 负载三轮各 47 通过，21.60、12.39、8.58 秒。

<a id="delivery"></a>

## 第七轮，实际交付包与验证范围（2026-12-23）

[Linux 构建任务](https://github.com/MerZlin/dsh-pet-indesktop/actions/runs/51163743937/job/158020681755)和[Apple Silicon 构建任务](https://github.com/MerZlin/dsh-pet-indesktop/actions/runs/51169087538/job/158039967154)分别完成打包。两包来自干净工作树，构建输入摘要同为 `2ac6b6f5172d2c9f871808932570db5ba9c8aeec842c6f7ac0842c0b28e240d7`。两次提交之间只改验收脚本、工作流和记录。下载时同时校验 Actions 外层归档及 `build.json` 中的安装包摘要，复制到交付目录后重新计算。此前报告中的 F 包为早期本地验收样本。

| 平台与构建提交 | 文件大小 | SHA256 |
| --- | ---: | --- |
| Linux x86_64 `6d65993a` | 584463034 B | `23d9bc033543b365ab0f3dd7e180507e11a58805236848b3f61995bd3164dee1` |
| macOS arm64 `9560a754` | 415813645 B | `927035c48862d2df7007e7ea35472f4d1c74d2c62d155fc526d9043569b15439` |

**Linux**　600 个 ELF 文件通过检查，14 项随包扩展均启用。把下载的归档传到 Ubuntu 24.04 VMware 客机，`install.py` 注册中文空格路径。独立配置目录从前版升级后读回 1.47 倍缩放、旅行停用标记及存档。通过 `verify_ci.py` 启动真实安装程序，三个复位入口都测得主宠中心 `(673, 416)`，子宠坐标未动。OCR 读到 `HELLO 123`，播放器读到 32.24 秒并切到下一首，网页返回「就绪」。宿主日志 `restore=2492ms`、`features=544ms`。完整交互输出 `all assertions passed`，重复开关设置后带窗退出 0。

**Apple Silicon**　macOS 15.8.3、Qt 6.9.3，490 个 Mach-O 文件均为 arm64，声明的最低系统最高为 14.0，应用 Info.plist 目标仍为 14.4。`ditto -x -k` 解压后在带中文和空格的路径执行 `--check --strict`，14 项扩展就绪，无错误。宿主 `restore=1062ms`、`features=253ms`。临时验收扩展打开原生 WebKit 页面，回环服务器收到 `GET /probe.html` 200，加载状态从「加载中」变为「就绪」，进程正常退出。运行前后 `codesign --verify --deep --strict` 均通过。本次使用临时签名，未配置正式 Developer ID 和公证，不能据此承诺面向公众下载后的 Gatekeeper 放行。未创建公开 Release。

**三平台结果**　`9560a754` 的离屏 XML 在每个系统收集 4192 项。Windows 4188 通过、4 跳过，macOS 和 Ubuntu 各 4176 通过、16 跳过。另有 Windows 14、Cocoa 2、X11 1 项原生测试通过，无失败。未使用第三方真实账号完成登录、发信或计费操作。Apple Music 和 Spotify 的真实会话仍需用户授权。桌面测试无法覆盖所有 Wayland 窗口或多屏硬件。

**本轮文件**　仅补交付记录。`README.md` +4/−4 更新平台状态，`docs/PETCORE-POSIX.md` +1/−1 说明解压和签名范围，`docs/PETCORE-LOG.md` +6/−0 与 `docs/PETCORE-LOG-INDEX.md` +1/−0 登记 L238，本报告 +20/−1 记录实物校验值和运行结果。没有修改运行时代码或依赖。
