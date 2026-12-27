# PetCore 5.0 独立构建与旧版兼容（2026-12-27）

基线为 PR #471 的 `44b09a60`，目标为 `main@34d810b1`。本报告只记录这次拆分，前序修复见[集成检查](PR-REPORT-PETCORE-471-2026-12-27.md)。
构建入口见 [PetCore 指南](PETCORE-GUIDE.md)和 [onedir 说明](ONEDIR_PACKAGING.md)。

## 一、核心特性

两套程序各自拥有入口、Python 媒体实现、DSH 插件、包内资源路径、用户配置及进程锁。
5.0 的启动和素材准备均可在旧版 `pet` 不可导入时工作。旧版仍由主分支的 `scripts/build_onedir.ps1` 构建。
这次本地构建使用 4.4 基线，4.5 仅作只读合并预演。

| Windows 输出 | PYZ 内 `pet` / `petcore` 模块数 | DSH | 动画素材 | 目录大小 |
| --- | --- | --- | --- | --- |
| `dist-onedir/dsh-pet-standalone-webm-chat/` | 235 / 0 | 0.2.0 | 106 组 v6 无损帧序列，共 25,423 帧 | 1,869.0 MiB |
| `dist-petcore/dsh-pet-core/` | 0 / 336 | 2.0.0 | 38 组 v6 无损帧序列，共 9,158 帧，另 68 段使用 WebM | 1,040.1 MiB |

## 二、修改文件说明

以下按 `git -c core.quotepath=false diff -M --numstat 44b09a60 93a0c06f` 统计本轮提交。改名文件列出原名和新名，二进制原样移动以 `–` 表示。

共 131 个文件，新增 23、修改 69、移动或重命名 39、删除 0。

| 文件 | 状态 | 新增 | 删除 | 改动与理由 |
| --- | --- | ---: | ---: | --- |
| `.github/workflows/pr-test.yml` | 修改 | 21 | 1 | 将两代 DSH、PetCore 与 Windows 高风险测试分进程运行，隔离 Qt 全局状态并保留每套门禁。 |
| `.gitignore` | 修改 | 1 | 0 | 忽略 5.0 本地构建目录，避免分发包随 PR 提交。 |
| `README.md` | 修改 | 731 | 199 | 恢复主分支使用说明，仅保留 5.0 指南入口，方便维护两套安装流程。 |
| `THIRD_PARTY_NOTICES.md` | 修改 | 29 | 26 | 分别标明共用资源和新增音效的来源与路径，让两种目录包都能追溯许可。 |
| `docs/AGENT_LINK_PROTOCOL.md` | 修改 | 1 | 60 | 还原旧版协议说明，5.0 的桥接约定归入自己的互操作文档。 |
| `docs/INDEX.md` | 修改 | 37 | 29 | 登记新指南、设置记录和拆分报告，保留旧版文档入口。 |
| `docs/INTEROP-ARCHITECTURE.md` | 修改 | 64 | 1 | 记录 5.0 安装源、通道和外部注册行为，明确与旧桥的边界。 |
| `docs/ONEDIR_PACKAGING.md` | 修改 | 7 | 1 | 补充两个构建入口与输出边界，防止清理或分发错误目录。 |
| `docs/PETCORE-ARCHITECTURE-MAP.html` | 修改 | 16 | 16 | 更新可视化架构图的解码器与资源归属，使图示对应实际依赖。 |
| `docs/PETCORE-ARCHITECTURE-MAP.md` | 修改 | 12 | 15 | 同步文字架构图的模块关系，去掉旧壳导入路径。 |
| `docs/PETCORE-ARCHITECTURE.md` | 修改 | 5 | 5 | 修正运行时媒体依赖说明，便于独立维护 5.0。 |
| `docs/PETCORE-GUIDE.md` | 新增 | 252 | 0 | 独立收录开发版的安装、扩展和打包指南，减少根文档交叉编辑。 |
| `docs/PETCORE-LOG-INDEX.md` | 修改 | 1 | 0 | 登记 L250，便于从索引定位隔离验证记录。 |
| `docs/PETCORE-LOG.md` | 修改 | 8 | 0 | 记录本轮改动、实机命令与风险，关联逐文件报告。 |
| `docs/PETCORE-MOD-FORMAT.md` | 修改 | 1 | 1 | 同步音乐诊断探针名称，便于按扩展文档复现识别问题。 |
| `docs/PETCORE-ROADMAP.md` | 修改 | 1 | 1 | 补充首跑供给模块的变更记录，避免沿用旧壳导入路径。 |
| `docs/PETCORE-SETTINGS-CHANGE-GATES.md` | 新增 | 445 | 0 | 单列 5.0 设置变更历史，防止两代版本在同一区段追加记录。 |
| `docs/PETCORE-SPEC.md` | 修改 | 6 | 7 | 明确媒体所有权和构建目标，去掉允许导入旧壳的历史约定。 |
| `docs/PR-REPORT-PETCORE-ISOLATION-2026-12-27.md` | 新增 | 232 | 0 | 记录差异、基准、双包运行、测试及冲突预演，供本轮审查。 |
| `docs/PR-REPORT-PETCORE-P4B2-2026-10-23.md` | 修改 | 2 | 2 | 保留参考分支的主题和提交号，去除工具前缀以遵循原有文案检查。 |
| `docs/SETTINGS-CHANGE-GATES.md` | 修改 | 2 | 436 | 保留旧版门禁和独立记录入口，减少相同位置的文档修改。 |
| `examples/petcore-mods/media.music/host/diagnostics.py` | 修改 | 1 | 1 | 更新诊断脚本指引，使示例能找到更名后的音乐探针。 |
| `examples/petcore-mods/media.music/host/recognizer.py` | 修改 | 1 | 1 | 同步识别模块的探针引用，使定位步骤可执行。 |
| `integrations/dsh-pet-bridge/cordis.patch.yml` | 修改 | 1 | 7 | 恢复旧桥配置，避免旧版启用 5.0 通道。 |
| `integrations/dsh-pet-bridge/index.js` | 修改 | 4 | 12 | 恢复主分支的事件转发逻辑，维持旧版协议。 |
| `integrations/dsh-pet-bridge/package.json` | 修改 | 2 | 7 | 恢复旧桥依赖和版本，维持主分支安装方式。 |
| `integrations/dsh-pet-bridge/verify_import.mjs` | 修改 | 3 | 3 | 复原旧桥源码校验，让原来的插件独立验收。 |
| `packaging/petcore.iss` | 修改 | 2 | 2 | 让安装器从 5.0 专属目录读写，避免与旧版发布目录重叠。 |
| `pet/click_sound.py` | 修改 | 14 | 56 | 还原旧版音效候选和缓存，专属音效只由新程序解析。 |
| `pet/config.py` | 修改 | 1 | 5 | 还原旧版音效枚举，避免新包标识写入旧配置。 |
| `pet/festival/calendar.py` | 修改 | 3 | 2 | 还原旧版日历注释，避免与 4.5 的覆盖范围维护重复。 |
| `pet/frameseq_clip.py` | 修改 | 31 | 53 | 移出 5.0 的抽帧和重播扩展，单独修复 Windows 退役通知回读已销毁对象的崩溃。 |
| `pet/island/balance.py` | 修改 | 2 | 1 | 还原旧版计价注释，减少与 4.5 的相邻修改。 |
| `pet/settings_widgets.py` | 修改 | 6 | 16 | 恢复旧版音效选择项，避免显示未随旧版分发的资源。 |
| `petcore/AGENTS.md` | 修改 | 5 | 5 | 收紧禁止依赖旧壳的开发约定，让后续新增媒体模块遵循同一边界。 |
| `petcore/README.md` | 修改 | 8 | 9 | 同步独立测试、构建和资源位置，便于贡献者复现。 |
| `assets/sounds/Deep!Seek!/Deep.mp3` → `petcore/assets/sounds/Deep!Seek!/Deep.mp3` | 移动或更名 | – | – | 移动原始 MP3，将音效源与对应的 5.0 专用资源放在一起。 |
| `assets/sounds/Deep!Seek!/Deep.wav` → `petcore/assets/sounds/Deep!Seek!/Deep.wav` | 移动或更名 | – | – | 移动播放用 WAV，保留同名优先规则并避免进入旧包。 |
| `assets/sounds/Deep!Seek!/Deep↑.mp3` → `petcore/assets/sounds/Deep!Seek!/Deep↑.mp3` | 移动或更名 | – | – | 移动原始 MP3，将音效源与对应的 5.0 专用资源放在一起。 |
| `assets/sounds/Deep!Seek!/Deep↑.wav` → `petcore/assets/sounds/Deep!Seek!/Deep↑.wav` | 移动或更名 | – | – | 移动播放用 WAV，保留同名优先规则并避免进入旧包。 |
| `assets/sounds/Deep!Seek!/肥鱼笑传1_纯净人声_01.mp3` → `petcore/assets/sounds/Deep!Seek!/肥鱼笑传1_纯净人声_01.mp3` | 移动或更名 | – | – | 移动原始 MP3，将音效源与对应的 5.0 专用资源放在一起。 |
| `assets/sounds/Deep!Seek!/肥鱼笑传1_纯净人声_01.wav` → `petcore/assets/sounds/Deep!Seek!/肥鱼笑传1_纯净人声_01.wav` | 移动或更名 | – | – | 移动播放用 WAV，保留同名优先规则并避免进入旧包。 |
| `assets/sounds/Deep!Seek!/肥鱼笑传1_纯净人声_02.mp3` → `petcore/assets/sounds/Deep!Seek!/肥鱼笑传1_纯净人声_02.mp3` | 移动或更名 | – | – | 移动原始 MP3，将音效源与对应的 5.0 专用资源放在一起。 |
| `assets/sounds/Deep!Seek!/肥鱼笑传1_纯净人声_02.wav` → `petcore/assets/sounds/Deep!Seek!/肥鱼笑传1_纯净人声_02.wav` | 移动或更名 | – | – | 移动播放用 WAV，保留同名优先规则并避免进入旧包。 |
| `assets/sounds/Deep!Seek!/肥鱼笑传1_纯净人声_03.mp3` → `petcore/assets/sounds/Deep!Seek!/肥鱼笑传1_纯净人声_03.mp3` | 移动或更名 | – | – | 移动原始 MP3，将音效源与对应的 5.0 专用资源放在一起。 |
| `assets/sounds/Deep!Seek!/肥鱼笑传1_纯净人声_03.wav` → `petcore/assets/sounds/Deep!Seek!/肥鱼笑传1_纯净人声_03.wav` | 移动或更名 | – | – | 移动播放用 WAV，保留同名优先规则并避免进入旧包。 |
| `assets/sounds/Deep!Seek!/肥鱼笑传1_纯净人声_04.mp3` → `petcore/assets/sounds/Deep!Seek!/肥鱼笑传1_纯净人声_04.mp3` | 移动或更名 | – | – | 移动原始 MP3，将音效源与对应的 5.0 专用资源放在一起。 |
| `assets/sounds/Deep!Seek!/肥鱼笑传1_纯净人声_04.wav` → `petcore/assets/sounds/Deep!Seek!/肥鱼笑传1_纯净人声_04.wav` | 移动或更名 | – | – | 移动播放用 WAV，保留同名优先规则并避免进入旧包。 |
| `assets/sounds/Deep!Seek!/肥鱼笑传2_纯净人声_01.mp3` → `petcore/assets/sounds/Deep!Seek!/肥鱼笑传2_纯净人声_01.mp3` | 移动或更名 | – | – | 移动原始 MP3，将音效源与对应的 5.0 专用资源放在一起。 |
| `assets/sounds/Deep!Seek!/肥鱼笑传2_纯净人声_01.wav` → `petcore/assets/sounds/Deep!Seek!/肥鱼笑传2_纯净人声_01.wav` | 移动或更名 | – | – | 移动播放用 WAV，保留同名优先规则并避免进入旧包。 |
| `assets/sounds/Deep!Seek!/肥鱼笑传2_纯净人声_02.mp3` → `petcore/assets/sounds/Deep!Seek!/肥鱼笑传2_纯净人声_02.mp3` | 移动或更名 | – | – | 移动原始 MP3，将音效源与对应的 5.0 专用资源放在一起。 |
| `assets/sounds/Deep!Seek!/肥鱼笑传2_纯净人声_02.wav` → `petcore/assets/sounds/Deep!Seek!/肥鱼笑传2_纯净人声_02.wav` | 移动或更名 | – | – | 移动播放用 WAV，保留同名优先规则并避免进入旧包。 |
| `assets/sounds/Deep!Seek!/肥鱼笑传2_纯净人声_03.mp3` → `petcore/assets/sounds/Deep!Seek!/肥鱼笑传2_纯净人声_03.mp3` | 移动或更名 | – | – | 移动原始 MP3，将音效源与对应的 5.0 专用资源放在一起。 |
| `assets/sounds/Deep!Seek!/肥鱼笑传2_纯净人声_03.wav` → `petcore/assets/sounds/Deep!Seek!/肥鱼笑传2_纯净人声_03.wav` | 移动或更名 | – | – | 移动播放用 WAV，保留同名优先规则并避免进入旧包。 |
| `assets/sounds/Deep!Seek!/肥鱼笑传2_纯净人声_04.mp3` → `petcore/assets/sounds/Deep!Seek!/肥鱼笑传2_纯净人声_04.mp3` | 移动或更名 | – | – | 移动原始 MP3，将音效源与对应的 5.0 专用资源放在一起。 |
| `assets/sounds/Deep!Seek!/肥鱼笑传2_纯净人声_04.wav` → `petcore/assets/sounds/Deep!Seek!/肥鱼笑传2_纯净人声_04.wav` | 移动或更名 | – | – | 移动播放用 WAV，保留同名优先规则并避免进入旧包。 |
| `assets/sounds/Deep!Seek!/肥鱼笑传2_纯净人声_05.mp3` → `petcore/assets/sounds/Deep!Seek!/肥鱼笑传2_纯净人声_05.mp3` | 移动或更名 | – | – | 移动原始 MP3，将音效源与对应的 5.0 专用资源放在一起。 |
| `assets/sounds/Deep!Seek!/肥鱼笑传2_纯净人声_05.wav` → `petcore/assets/sounds/Deep!Seek!/肥鱼笑传2_纯净人声_05.wav` | 移动或更名 | – | – | 移动播放用 WAV，保留同名优先规则并避免进入旧包。 |
| `assets/sounds/duck/Ya1.wav` → `petcore/assets/sounds/duck/Ya1.wav` | 移动或更名 | – | – | 移出第一份转码鸭叫，旧版只枚举主分支的 MP3。 |
| `assets/sounds/duck/Ya2.wav` → `petcore/assets/sounds/duck/Ya2.wav` | 移动或更名 | – | – | 移出第二份转码鸭叫，旧版只枚举主分支的 MP3。 |
| `assets/sounds/to鲸wu/token.mp3` → `petcore/assets/sounds/to鲸wu/token.mp3` | 移动或更名 | – | – | 移动原始 MP3，将音效源与对应的 5.0 专用资源放在一起。 |
| `assets/sounds/to鲸wu/token.wav` → `petcore/assets/sounds/to鲸wu/token.wav` | 移动或更名 | – | – | 移动播放用 WAV，保留同名优先规则并避免进入旧包。 |
| `assets/sounds/to鲸wu/token↑.mp3` → `petcore/assets/sounds/to鲸wu/token↑.mp3` | 移动或更名 | – | – | 移动原始 MP3，将音效源与对应的 5.0 专用资源放在一起。 |
| `assets/sounds/to鲸wu/token↑.wav` → `petcore/assets/sounds/to鲸wu/token↑.wav` | 移动或更名 | – | – | 移动播放用 WAV，保留同名优先规则并避免进入旧包。 |
| `assets/sounds/to鲸wu/wu↑.mp3` → `petcore/assets/sounds/to鲸wu/wu↑.mp3` | 移动或更名 | – | – | 移动原始 MP3，将音效源与对应的 5.0 专用资源放在一起。 |
| `assets/sounds/to鲸wu/wu↑.wav` → `petcore/assets/sounds/to鲸wu/wu↑.wav` | 移动或更名 | – | – | 移动播放用 WAV，保留同名优先规则并避免进入旧包。 |
| `assets/sounds/to鲸wu/鲸鲸.mp3` → `petcore/assets/sounds/to鲸wu/鲸鲸.mp3` | 移动或更名 | – | – | 移动原始 MP3，将音效源与对应的 5.0 专用资源放在一起。 |
| `assets/sounds/to鲸wu/鲸鲸.wav` → `petcore/assets/sounds/to鲸wu/鲸鲸.wav` | 移动或更名 | – | – | 移动播放用 WAV，保留同名优先规则并避免进入旧包。 |
| `assets/sounds/to鲸wu/鲸！.mp3` → `petcore/assets/sounds/to鲸wu/鲸！.mp3` | 移动或更名 | – | – | 移动原始 MP3，将音效源与对应的 5.0 专用资源放在一起。 |
| `assets/sounds/to鲸wu/鲸！.wav` → `petcore/assets/sounds/to鲸wu/鲸！.wav` | 移动或更名 | – | – | 移动播放用 WAV，保留同名优先规则并避免进入旧包。 |
| `petcore/content/legacy.py` | 修改 | 1 | 1 | 从本端读取帧序列供给逻辑，使旧素材适配只依赖文件格式。 |
| `petcore/ctl/common.py` | 修改 | 1 | 1 | 更新延迟导入说明，避免误导命令行工具维护者。 |
| `integrations/dsh-pet-bridge/channel.js` → `petcore/integrations/dsh-pet-bridge/channel.js` | 移动或更名 | 0 | 0 | 把通道实现随 5.0 插件移动，确保相对导入仅命中本端文件。 |
| `petcore/integrations/dsh-pet-bridge/cordis.patch.yml` | 新增 | 10 | 0 | 单列新桥的加载配置，避免覆盖旧版的插件声明。 |
| `petcore/integrations/dsh-pet-bridge/index.js` | 新增 | 1133 | 0 | 单列 v2 消息、授权与实例路由入口，允许两个版本独立演进。 |
| `petcore/integrations/dsh-pet-bridge/package.json` | 新增 | 26 | 0 | 提供独立包标识信息与版本，供 5.0 安装时校验。 |
| `petcore/integrations/dsh-pet-bridge/verify_import.mjs` | 新增 | 90 | 0 | 为新桥保留导入检查，在本端目录验证源码约束。 |
| `petcore/media/backends.py` | 修改 | 2 | 2 | 切换 WebM 与 GIF 后端入口，消除运行期旧壳依赖。 |
| `petcore/media/click_sound.py` | 修改 | 24 | 20 | 按包缓存 5.0 音效，缺少小黄鸭 WAV 时才回落同名 MP3，防止两端出现重复候选。 |
| `petcore/media/clip.py` | 修改 | 1 | 1 | 切换到本端帧序列播放器，使抽帧逻辑可独立演进。 |
| `petcore/media/codecs/__init__.py` | 新增 | 6 | 0 | 建立本地解码模块边界，明确维护范围。 |
| `petcore/media/codecs/ffmpeg_hide.py` | 新增 | 52 | 0 | 本地提供 ffmpeg 隐窗参数，避免启动解码时加载旧程序。 |
| `petcore/media/codecs/frame_cache.py` | 新增 | 97 | 0 | 保留帧缓存和复用机制，使解码器可独立管理内存。 |
| `petcore/media/codecs/frameseq_clip.py` | 新增 | 986 | 0 | 保留抽帧和重播接口，在创建时记录预取编号，仅接受当前对象的退役确认。 |
| `petcore/media/codecs/frameseq_provision.py` | 新增 | 2440 | 0 | 保留转换、世代检查和按需准备行为，允许独立选择帧序列。 |
| `petcore/media/codecs/gif_clip.py` | 新增 | 83 | 0 | 仅提取 GIF 播放适配器，避免引入旧窗口与整个媒体库。 |
| `petcore/media/codecs/mem_debug.py` | 新增 | 191 | 0 | 保留可选内存诊断，使底层解码排查无需加载旧运行时。 |
| `petcore/media/codecs/perfstats.py` | 新增 | 188 | 0 | 保留性能统计接口，供独立解码器采集计数。 |
| `petcore/media/codecs/webm_clip.py` | 新增 | 3026 | 0 | 保留流式解码与生命周期管理，使用独立元数据缓存防止版本互扰。 |
| `petcore/media/codecs/win_job.py` | 新增 | 208 | 0 | 保留 Windows 子进程回收，确保新程序可自行管理 ffmpeg。 |
| `petcore/media/provision.py` | 修改 | 2 | 2 | 让空闲转换只调用本端供给模块，避免两套后台状态耦合。 |
| `petcore/platform/bundle.py` | 修改 | 10 | 5 | 声明专用资源和共用 Hermes，构建自检可发现缺失的插件或音效。 |
| `petcore/platform/dsh_install.py` | 修改 | 2 | 2 | 从本端目录解析安装源，确保源码与冻结版部署相同的桥。 |
| `petcore/platform/session.py` | 修改 | 10 | 0 | 在退出回调前设置会话结束标志，阻止解码线程继续拉起新进程。 |
| `petcore/ui/settings/page_interaction.py` | 修改 | 1 | 1 | 在设置中显示实际音效目录，避免用户去旧资源路径查找新增文件。 |
| `scripts/build_onedir.ps1` | 修改 | 0 | 18 | 恢复主分支打包参数，移除专为新程序加入的 WebView 要求。 |
| `scripts/build_petcore.ps1` | 修改 | 32 | 13 | 隔离工作目录与产物，排除旧程序并核对新桥摘要，避免两代混包。 |
| `scripts/build_petcore_posix.py` | 修改 | 3 | 5 | 去除旧壳扫描与隐式导入，在两个 POSIX 目标显式排除旧应用。 |
| `scripts/ci_shards.py` | 修改 | 10 | 20 | 恢复原有 Windows 分片实现，把生命周期隔离放入 PR 流程。 |
| `scripts/music_probe.py` → `scripts/petcore_music_probe.py` | 移动或更名 | 6 | 6 | 按 5.0 命名诊断脚本，避免占用旧版的通用脚本名。 |
| `scripts/prepare_petcore_assets.py` | 修改 | 5 | 3 | 调用本端转换模块，排除旧构建的预览图和完整缓存，保持 38 段选择可复现。 |
| `scripts/slim_bundle.py` | 修改 | 0 | 5 | 还原旧包裁剪清单，防止旧版构建被 5.0 的 WebView 依赖阻塞。 |
| `tests/conftest.py` | 修改 | 2 | 35 | 从独立测试模块复用语音保护，旧版单独运行时无需加载新应用。 |
| `tests/frameseq_retirement.py` | 新增 | 20 | 0 | 用真实 Qt 线程和销毁事件构造迟到通知，供两侧分别验证清理时序。 |
| `tests/petcore_pytest.py` | 新增 | 81 | 0 | 提供 5.0 独立设备、语音、窗口清理和禁止旧壳加载的测试夹具。 |
| `tests/test_bridge_instance_scope.js` | 修改 | 2 | 6 | 还原旧桥实例路由断言，保持旧插件语义。 |
| `tests/test_bridge_manifest.js` | 修改 | 2 | 2 | 恢复主分支的插件清单校验，防止旧包被要求携带 v2 通道。 |
| `tests/test_bundle_slim.py` | 修改 | 0 | 2 | 恢复旧包裁剪测试，避免把新程序特有的库列为旧版必需。 |
| `tests/test_ci_shards.py` | 新增 | 16 | 0 | 验证三组 Windows 测试先运行再排除，防止分片遗漏或吞掉失败。 |
| `tests/test_ci_workflows.py` | 修改 | 0 | 14 | 移除对改造版分片函数的绑定，改由单独工作流测试校验隔离行为。 |
| `tests/test_click_sound.py` | 修改 | 3 | 4 | 恢复旧版鸭叫素材断言，维持原版候选规则。 |
| `tests/test_desktop_pet_features.py` | 修改 | 2 | 28 | 恢复主分支的功能与文案检查，保留旧版约束。 |
| `tests/test_frameseq_clip.py` | 修改 | 10 | 31 | 移出抽帧测试，新增已销毁对象的迟到通知不得释放当前播放器的回归。 |
| `tests/test_memory_recall.py` | 修改 | 1 | 1 | 去掉与相邻改动重叠的注释，保留可重复的注入时间。 |
| `tests/test_petcore_architecture.py` | 修改 | 3 | 5 | 禁止本端所有 Python 模块及素材构建脚本导入旧程序，堵住历史例外。 |
| `tests/test_bridge_approval_fingerprint.js` → `tests/test_petcore_bridge_approval_fingerprint.js` | 移动或更名 | 1 | 1 | 将授权指纹测试指向本端 v2 插件，避免测试错版本。 |
| `tests/test_bridge_approval_grant.js` → `tests/test_petcore_bridge_approval_grant.js` | 移动或更名 | 1 | 1 | 将授权授予测试指向本端 v2 插件，保留独立鉴权覆盖。 |
| `tests/test_petcore_bridge_instance_scope.js` | 新增 | 150 | 0 | 按 5.0 的消息约定验证多实例隔离，防止跨实例事件泄漏。 |
| `tests/test_petcore_bridge_manifest.js` | 新增 | 27 | 0 | 校验本端插件清单，防止打包时误用旧桥。 |
| `tests/test_bridge_reasoning_frames.js` → `tests/test_petcore_bridge_reasoning_frames.js` | 移动或更名 | 1 | 1 | 将推理帧测试指向本端 v2 插件，独立验证事件格式。 |
| `tests/test_petcore_candidate_packaging.py` | 修改 | 136 | 0 | 验证无旧壳播放、素材筛选、包输出和独立 CI，避免旧构建文件混入。 |
| `tests/test_petcore_cli.py` | 修改 | 14 | 2 | 让源码自检覆盖完整帧缓存和强制 WebM，避免旧版打包后出现误报。 |
| `tests/test_petcore_click_sound.py` | 修改 | 29 | 12 | 验证本端每套音效的实际文件与可选项，避免绑定旧版枚举。 |
| `tests/test_petcore_frameseq_clip.py` | 新增 | 84 | 0 | 用 Qt 事件验证抽帧时长和预取对象换代后的退役通知，覆盖新播放器的两处风险。 |
| `tests/test_petcore_legacy.py` | 修改 | 1 | 1 | 将升级后素材选择测试改为本端供给模块，避免旧版实现左右结果。 |
| `tests/test_petcore_music_title.py` | 修改 | 31 | 42 | 用 22 组固定输入与预期取代运行时跨包比对，保留移植行为基准。 |
| `tests/test_petcore_platform.py` | 修改 | 1 | 1 | 让转换测试替换实际使用的本端模块，避免误测旧实现。 |
| `tests/test_petcore_posix_packaging.py` | 修改 | 3 | 2 | 验证 POSIX 依赖和排除规则，阻止旧程序进入新目录包。 |
| `tests/test_petcore_provision_idle.py` | 修改 | 2 | 2 | 让空闲转换测试覆盖本端准备队列，避免污染旧版任务。 |
| `tests/test_petcore_session.py` | 修改 | 9 | 2 | 确认系统结束消息会在回调前同时阻止两条媒体路径继续启动。 |
| `tests/test_requested_regressions.py` | 修改 | 91 | 0 | 恢复旧版 README 与界面、启动条件等一致性回归，避免拆分时丢失覆盖。 |

## 三、实现要点

- `petcore/media/codecs/` 从 `44b09a60` 中沿用已经验证的 WebM、帧序列、转换、进程管理与缓存代码。GIF 仅取 QMovie 适配类。与旧版共享 v6 素材格式，按构建检查常量验证一致性。本端 SessionWatcher 在通知退出前设置两个后端共用的关机标志。WebM 元数据缓存单独使用 `dsh-pet-core-media-meta-cache.json`。
- 旧版继续使用 `integrations/dsh-pet-bridge`。5.0 的源码和冻结资源均以 `petcore/integrations/dsh-pet-bridge` 为准。构建时比对插件文件摘要并拒绝混入旧插件。两套程序共用未改动的 Hermes 资源和基础角色素材。两组新增音效和小黄鸭 WAV 移至 `petcore/assets/sounds/`，避免旧版枚举同名双份候选。旧版共享素材目录只增加表情元数据和步幅分段字段，旧版解析仍使用原步幅与曲线。
- Windows 构建默认将工作目录、spec、自检与可选安装器放在 `dist-petcore/` 下。`-OutputRoot` 拒绝仓库根、旧版产物目录及其子目录。Windows、Linux、macOS 的 5.0 构建均排除 Python 包 `pet`。安装器不再使用历史单文件发布目录。
- PR 流程先在独立进程执行 PetCore 测试，加载本端设备、对话框和 TTS 夹具，并在会话结束时核对旧版应用未被加载。Windows 的静默模式、内存回收、快捷聊天另行执行。每组成功后才把对应路径从后续收集移出。主分支的分片脚本保持原样，所有检查失败仍会阻止通过。
- 相对主分支，`pet/` 的差异收窄为 6 个文件、+30/−16 行。保留 `app.py` 的延迟销毁、`overlay_shell.py` 和 `sprite_menu.py` 的子菜单所有权、`chat/memory.py` 的注入时钟、`frameseq_provision.py` 的 Pillow 兼容。时钟和 Pillow 的原始失败见[集成报告](PR-REPORT-PETCORE-471-2026-12-27.md)及[早期兼容验证](PR-REPORT-PETCORE-P4C3-A-2026-10-24.md)。

- 本机复跑发现 `pet/frameseq_clip.py:621` 在收到退役信号时调用 `self.sender()` 发生访问冲突。两个实现都改为发出当前 worker 的整数编号，按编号忽略迟到确认。Qt 会在对象销毁时断开信号，接收端不再反向断开已销毁对象的连接。旧版这处小修复采用与 #463 一致的信号约定和注释，注释内的 `evidence/45/` 指向 4.5 开发记录。本轮取证和新回归见第六节，未引入 4.5 的其他播放器改动。

## 四、性能分析

Windows x64，CPython 3.12.10、PySide6 6.12.0、Pillow 13.0.0。用 `python .scratch/isolation_perf.py` 在改动前后各启动 9 个全新解释器。
进程内用 `time.perf_counter()` 与 `psutil.Process()` 记录导入素材准备、DSH 安装和媒体模块的耗时及工作集变化，再分别执行 2,000 次 `plugin_root()` 和 25 次 `selected_clips(videos)`。下表为进程间中位数。

| 指标 | 拆分前 | 拆分后 |
| --- | ---: | ---: |
| 导入耗时（ms） | 171.211 | 135.479 |
| 导入工作集增量（MiB） | 25.523 | 17.871 |
| 单次定位 DSH 插件（μs） | 182.773 | 157.573 |
| 单次从 106 段选取 38 段（μs） | 4,544.772 | 4,106.000 |
| 循环结束时相对循环前的工作集增量（MiB） | 0.016 | 0.012 |
| 循环净增线程 / 已导入旧版模块 | 0 / 9 | 0 / 0 |

结果只涵盖所列准备路径。缓存及机器负载可能改变耗时，不能据此推算长期播放帧率或常驻内存。
稳态播放沿用既有解码器，不同时启动两份后端。媒体线程读取进程内布尔值，播放热路径没有新增文件扫描、网络请求或线程。
插件路径仍在查询状态或安装时解析，首轮 5.0 WebM 元数据不能命中旧版临时文件，可能重新探测并写入独立缓存。
音效首次扫描和命中缓存分别用 `python .scratch/duck-bench.py` 测量。按拆分前后各自资源布局调用实际解析函数 15 轮，每轮先清候选缓存再逐次查询 20,000 次。小黄鸭首次查询的中位数由 310.4 μs 变为 316.4 μs，缓存命中由 7.698 μs 变为 5.082 μs。循环净增线程和工作集中位数均为 0。增加一次本机目录遍历，只在小黄鸭首查时触发，缓存中仍保留两条播放路径。无新增网络请求。

在同一台机器上运行 `python .scratch/bench-retire.py petcore.media.codecs.frameseq_clip` 及 `python .scratch/bench-retire.py pet.frameseq_clip`，全仓复跑期间各预热 25 个实例，再各关闭 20 批、每批 25 个实例。由真实 Qt 事件循环等到每批确认完成。5.0 与旧版每次调用 `close()` 的耗时中位数为 49.486 / 48.180 μs，每批排空的中位数为 2.708 / 2.582 ms。500 次后两边的播放器和 worker 强引用表长度均为 0，净增线程均为 0，工作集分别增加 0.117 / 0.227 MiB。编号只在创建或换挂 worker 时取一次，每次退役沿用原有的单条排队信号，多携带一个整数。没有增加逐帧工作、系统调用、网络或磁盘读写。

额外的桥接文件摘要比对只在构建时执行。两套 Windows 构建各记录最后一次完整运行，旧版为 342.66 秒，5.0 为 242.26 秒。旧版构建前生成 106 段无损素材另用 855.9 秒。

## 五、实机运行记录

使用 Windows 本机独立工作树，构建依赖来自已有虚拟环境，PyInstaller 6.22.3。未修改原工作树里的素材与真实用户配置。

1. `python scripts/check_frameseq_bundle.py` 最初返回 `FAIL`，38 组缓存为旧档，另缺 68 组。通过 `python .scratch/regen.py` 以 6 个独立进程按唯一目标目录调用 `tools/convert_frameseq.py` 所用的 `convert_clip`，顺序等价命令为 `python tools/convert_frameseq.py --character shenshen --include random,events`。复检输出 `[frameseq-gate] PASS: 每个 clip 都有当前世代的帧序列产物，可以出包`。
2. `pwsh -NoProfile -File scripts/build_petcore.ps1 -Clean -PythonPath <venv>/Scripts/python.exe`，进程退出 0。冻结自检输出 `[petcore] confirmed shenshen playback: 38 WebP sequences, 68 WebM clips` 及 `check: menu_template=json characters=1 builtin_images=24 daily_lines=1200 strict=True`。
3. `pwsh -NoProfile -File scripts/build_onedir.ps1 -Variant webm-chat -SkipZip`，进程退出 0。结果包含 `[smoke] bundle DLL chain OK`、`[smoke] exe window appeared after 3.6s` 和 `[smoke] --settings window appeared after 1.8s`。
4. 用 `python .scratch/audit-packages.py` 调用 `PyInstaller.archive.readers.CArchiveReader` 打开每个 EXE 的 `PYZ.pyz`，按模块全名及点分前缀计数。逐一比对随包 DSH 五个或四个文件与各自源码的完整字节，核对专用音效只在 5.0 中，检查 EXE 的退役回调已接收编号且不再调用 `sender`，并统计 `meta.json`。结果见第一节。
5. `python .scratch/isolated_desktop.py .scratch/dual.ps1` 在独立 Win32 桌面启用真实 Qt Windows 后端，共用同一个新建的临时 APPDATA。先后启动两份 EXE，同时枚举两个进程的可见窗口。PetCore 窗口 461×259，2.92 秒出现，旧版窗口 1536×912，2.63 秒出现。前者创建 `dsh-pet-core/petcore.lock` 与 `config.json`，后者创建 `dsh-pet-standalone-webm-chat/overlay-instance.lock` 与 `config-slot-0.json`，记录为 `concurrent windows and separate profiles OK`。未创建 `.dsh`，结束后两边残留子进程均为 0。
6. 用 `python .scratch/package_isolated.py petcore`、`python .scratch/package_final.py onedir` 在本地移出两套构建目录中的 25 个及 4 个生成缓存文件，分别打 ZIP 并用 `ZipFile.testzip()` 校验全部条目，均通过。本地档案仅供实机复核，未上传。
   另执行 `python .scratch/isolated_desktop.py .scratch/check-zip.ps1`，按下表摘要校验、分别解压并逐字节比对两个 EXE。解压版的窗口分别在 2.96 秒、2.00 秒后出现，配置文件和进程锁断言均通过，退出测试后两边残留子进程均为 0。全程 94.46 秒。

| 本地 ZIP | 文件数 | 大小 | SHA-256 |
| --- | ---: | ---: | --- |
| `dsh-pet-core-portable.zip` | 9,846 | 774.84 MiB | `c2889c35b29608e5de2c07196698454552d25d3df53d246a8bdf8d8ead2f4ad3` |
| `dsh-pet-standalone-webm-chat-portable.zip` | 26,740 | 1,663.73 MiB | `2118d4465fd5fff57fbf10268c76d0c86ecb50aff87d77c7aab7dadc427e4784` |
7. `python .scratch/clean-check.py` 用 `git checkout-index` 导出 593 个文件，包含 5.0 源码、必要脚本、资源、38 段清单和选定测试。确认 `find_spec("pet") is None`，且没有旧版 DSH 或本机生成的帧序列目录。运行 `python -m petcore --check --strict`，得到 `{'webm': 106} []`，打包选择函数返回 38，真实 GIF、WebM 首帧、音效、CLI、退役和构建素材测试共 24 项通过。

## 六、测试与验证

- 新的导入、打包和 DSH 隔离测试在改实现前 5 项失败，修复后首轮 150 项通过。关机标志测试先有 2 项失败，新增音效路径有 3 项失败。修复后对应专项组分别为 97 和 53 项通过。独立子进程将 `sys.modules["pet"]` 设为 `None`，验证 GIF 换帧与真实 WebM 首帧。
- 临时撤除 3 处旧版 Qt 修复，Windows Python 3.13.17 / Qt 6.12.1 的 200 项通过，但 Python 3.11.17 / Qt 6.11.1 / Pillow 11.2.1 执行 `python -m pytest -q tests/test_settings_exit_lifecycle.py tests/test_sprite_menu.py tests/test_overlay_tray_routing.py tests/test_frameseq_unblend_v4.py` 实测 6 失败、55 通过，含原生退出码 3221225477。恢复修复后 61 项通过。
- `node --test tests/test_bridge_*.js` 44 项通过，`node --test tests/test_petcore_bridge_*.js` 27 项通过。两个插件目录各自执行 `node verify_import.mjs` 均输出 `source bans OK`。命令中的通配符由 shell 展开。
- `python .scratch/stress-split.py` 启动 16 个低优先级计算进程，三轮开始时 CPU 均为 100%。每轮用独立夹具跑 PetCore 的目录包、帧序列、帧率、WebP、会话结束、空闲转换、DSH 与窗口启动，共 82 项。旧版跑设置退出、菜单路由、静默模式、内存回收、快捷聊天与帧序列，共 205 项。三轮均通过，耗时依次为 11.93 / 21.23、11.39 / 21.09、12.15 / 23.38 秒。负载进程已回收。
- 旧版补齐 106 组帧序列后，原源码检查报 `KeyError: 'webm'`。分别运行 `python -m petcore --check --frameseq auto` 和 `--frameseq off`，得到 `{"frameseq":106}` 与 `{"webm":106}`。改为校验自动模式的总数、后端类型和关闭帧序列时的 WebM 全覆盖，定向复测 2 项通过。冻结版仍强制校验 38 组和 68 段。
- `tests/test_frameseq_clip.py::test_closed_clips_keep_pin_tables_bounded_and_wrappers_collectable` 触发 `Windows fatal exception: access violation`，栈顶为 `_on_worker_retired`。新增用例在 Qt 预取线程真正销毁旧对象后才投递 GUI 通知。两端改前均报 `AssertionError: a stale acknowledgement released a live clip`。修改后在 Python 3.11.17 与 3.13.17 分别执行 `python -m pytest -q tests/test_frameseq_clip.py tests/test_frameseq_prefetch_watchdog.py tests/test_frameseq_provision.py` 各 152 通过，独立运行 5.0 的帧序列、音效、闲时准备和会话结束共各 33 通过。
- 音效目录移动前，旧版 `resolve_click_sound_candidates` 返回 `Ya1.mp3, Ya1.wav, Ya2.mp3, Ya2.wav`。专用路径、缺少单个 WAV 时的回退以及设置路径展示 3 项测试先失败。调整资源后，旧版仅返回两个 MP3，5.0 返回两个 WAV。两边的打包、声明和音效相关专项分别通过 60 和 63 项。
- `python .scratch/stress-final.py` 在最后一次播放器修改后重新跑三轮，16 个低优先级进程将 CPU 占满。在首轮清单上增加点击音效和帧序列看门狗，另有两个退役回归。每轮 PetCore 101 项和旧版 211 项均通过，耗时分别为 21.80 / 25.62、13.09 / 21.79、13.45 / 23.92 秒。负载进程全部退出。
- 先跑旧版图标生成器再打 5.0，发现多带了根目录的 `assets/icon-preview.png`。复现测试得到 `1 failed, 1 passed`。按路径排除根预览图和缓存目录后 `2 passed`，同名角色文件保留，源文件不变。先打旧版再打 5.0，确认 `icon.ico` 仍在，5.0 最终目录包未携带构建预览图。
- 新增预览图回归前全仓 13,080 项通过，24 项跳过，耗时 545.2 秒。
- 全部打包修改后以 `python .scratch/stress-verified.py` 重跑，三轮 CPU 均为 100%，每轮 102 + 211 项全部通过。耗时分别为 22.64 / 26.38、14.69 / 31.52、19.79 / 32.37 秒。
- Windows CPython 3.13.17、PySide6 6.12.1 上以 `python .scratch/full-release.py` 运行完整套件。先执行 `python -m pytest -q --collect-only`，再按 PR 工作流将 677 个文件拆为 10 个进程，逐一对比收集清单与每组 JUnit 结果。独立的 257 个 PetCore 测试文件使用 `--noconftest -p tests.petcore_pytest`，Windows 旧版 3 个生命周期组、4 个分片和另 2 个隔离组均保留。实际报告 `Counter({'passed': 13081, 'skipped': 24}) 13105 elapsed 542.8`，10 个进程退出码均为 0，文件无遗漏和重复。PetCore 3,759 项通过、4 项跳过。`ruff check .` 显示 `All checks passed!`，文档、架构与流程专项 562 项通过。

## 七、已知限制与后续

`git merge-tree --write-tree --name-only` 以 #463 的 `59380fea` 和共同基线 `34d810b1` 预演。与拆分前 `44b09a60` 相比，重叠路径从 43 减至 23，文本冲突从 23 个文件减至 3 个文件、4 处。其中 20 个文件可自动合并。未写入 #463，未合并两条分支。
剩余为 `pet/app.py`（4.5 调整了窗口退出路径）、`pet/chat/memory.py`（命中缓存选取与时钟相邻）、`tests/test_balance.py`（两处节假日表边界断言）。自动合并成功的共享文件仍需在 4.5 确定后执行集成测试。

两套程序使用同一个外部 DSH profile 和插件标识，手动安装会切换其指向。没有在真实用户账号安装 DSH、发送关机消息、签名或发布。此次只实际构建 Windows 目录包。本机的 Windows 工具链无法原生验证 Linux/macOS 的系统库与签名，POSIX 此轮仅做打包契约测试。

## 八、风险与回滚

两套媒体实现今后需要分别维护。修改世代档位、ffmpeg 启动或关闭流程时，两侧都要验证格式与关机行为。若需回退，可在 PR 分支撤销本次隔离提交并重新构建。不要用旧目录包覆盖 5.0，也不要删除用户配置。

## 九、Ubuntu 的 WebM 窗口测试（追加于 2026-12-27）

[首次隔离后的 Ubuntu 3.11 日志](https://github.com/MerZlin/dsh-pet-indesktop/actions/runs/52076344745/job/161022532688)在 `test_legacy_character_plays_webm` 报 `assert None is not None`。当时窗口已创建播放对象，但 100 次 `QTest.qWait(50)` 后仍未收到图像。独立测试汇总为 `1 failed, 3746 passed, 16 skipped`，没有可定位的解码器异常。macOS 3.11 和 Windows 3.11、3.13 均通过同一步骤。

本次追加以 `git diff -M --numstat 93a0c06f` 统计。只变更已有测试与记录，应用和已验收的 ZIP 内容保持不变。

| 文件 | 新增 | 删除 | 改动与理由 |
| --- | ---: | ---: | --- |
| `tests/test_petcore_window_smoke.py` | 33 | 8 | 让真实 Qt 事件循环等待首帧或错误，减少反复轮询，失败时也关闭窗口、定时器和解码器。 |
| `docs/PETCORE-LOG.md` | 6 | 0 | 记录 L251 的现象、实测与限制，便于跟踪时序问题。 |
| `docs/PETCORE-LOG-INDEX.md` | 1 | 0 | 登记 L251，使日志可从索引检索。 |
| `docs/PR-REPORT-PETCORE-ISOLATION-2026-12-27.md` | 25 | 1 | 固定前次统计的提交区间，追加本轮首帧实测与复跑结果。 |

### 验证方式与开销

- `window.start()` 返回时已有画面就直接核验。否则在真实的播放器上追加窗口首帧和错误通知，收到任一信号后立即退出事件循环。30 秒单次定时器只限制最长等待时间。仍强制关闭帧序列，确认素材为 WebM，帧目录为空，窗口持有有效的 QImage 和 QPixmap。原有用例未跳过或重试。
- Windows x64，Python 3.11.17、PySide6 6.11.3、imageio-ffmpeg 0.8.2，与此次 Ubuntu 任务使用相同的 Qt 和媒体依赖版本。在全仓复跑期间执行 `python .scratch/frame-pairs.py`，两种等待方式交替先后顺序，各开 6 个独立进程。使用离屏 Qt、真实角色和 ffmpeg。通过 `time.perf_counter()` 分别计量启动至首帧回调、启动至等待返回。
- 12 次均收到图像。原循环的首帧和等待返回中位数分别为 1.223 秒和 2.721 秒，事件循环分别为 1.067 秒和 1.236 秒。这组数据说明测试等待方式的差别，不能据此认定 Ubuntu 上唯一的故障原因，也不表示产品解码速度改变。
- 变更只在本用例生效。每次创建 1 个局部事件循环和 1 个单次定时器，至多等待一次。窗口关闭后释放回调，不新增线程、媒体进程、网络请求或文件写入路径。发布程序没有新增逻辑或常驻对象。
- 本机 `python -m pytest -q --noconftest -p tests.petcore_pytest tests/test_petcore_window_smoke.py tests/test_petcore_candidate_packaging.py::test_media_and_asset_builder_are_independent_of_legacy_python tests/test_petcore_gif_input.py` 在 Qt 6.11.3 结果为 `10 passed in 5.09s`，首帧窗口用例用时 1.34 秒。
- `python .scratch/frame-clean.py` 从 Git 暂存区导出包含新窗口测试的最小运行目录，未提供旧程序、旧桥或帧缓存。严格自检输出 `{'webm': 106} []`，Qt 6.11.3 的 25 项检查全部通过。
- `python .scratch/stress-frame.py` 启动 16 个低优先级计算进程，三轮 CPU 均为 100%。每轮 Windows Python 3.11.17 / Qt 6.11.3 和 Python 3.13.17 / Qt 6.12.1 各通过 55 项媒体和窗口测试。三轮本例的调用用时分别为 2.20 / 1.09、1.18 / 1.15、1.08 / 1.11 秒，负载进程已退出。
- `python .scratch/full-frame.py` 分组执行全仓并比对 JUnit 记录和原始清单，输出 `Counter({'passed': 13081, 'skipped': 24}) 13105 elapsed 560.7`。10 个进程退出码均为 0。`ruff check .` 和 562 项文档、架构及工作流检查均通过。
