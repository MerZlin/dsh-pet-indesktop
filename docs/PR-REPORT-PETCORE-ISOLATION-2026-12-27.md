# PetCore 5.0 独立构建与旧版兼容（2026-12-27）

> 本文第十节记录 4.5 进入主分支后的最终对齐。第一至九节保留在 4.4 上的排查和测量，包内容与冲突状态以第十节为准。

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

## 十、4.5 合入主分支后的双包验证

### 基线与冲突

- 上游已将 [#463](https://github.com/MerZlin/dsh-pet-indesktop/pull/463) 的 `59380fea` 合入 `main@28d4dc2f`，两棵文件树相同。随后主分支的 `c72535df` 补齐了 4.5 助手技能与许可证。这里只把主分支同步到 [#471](https://github.com/MerZlin/dsh-pet-indesktop/pull/471) 的草稿分支。
- 在共同起点 `34d810b1` 上用 `git merge-tree --write-tree --name-only` 分别比较 `44b09a60`、`e8b6f19d` 与 `59380fea`。拆分前 43 个重叠路径中 23 个文件冲突。拆分后 23 个重叠路径中还剩 3 个文件、4 处冲突。
- `pet/app.py` 的窗口退出流程、`pet/chat/memory.py` 的归档时钟和 `tests/test_balance.py` 的两处日期边界均按 4.5 处理。`git ls-files -u` 无输出。`git diff --cached c72535df -- pet/ integrations/ scripts/build_onedir.ps1 scripts/ci_shards.py` 为空。同步后的 PR 与原 4.5 改动还触及 16 个相同路径，包含文档、测试环境和源码清单，这些都已完成合并。
- 对齐前的 `e8b6f19d` 已通过[独立调度的四组检查](https://github.com/MerZlin/dsh-pet-indesktop/actions/runs/52079801685)。对齐后的自动结果以当前 PR 的检查为准。

### 修改文件说明

前两列来自 `git diff --no-renames --numstat 34d810b1 e8b6f19d` 和 `git diff --cached --no-renames --numstat c72535df`，显示 PR 相对各自基线的净贡献。第三列为 `git diff --cached --no-renames --numstat e8b6f19d`，含上游在共享文件上的改动。仅列本次修改、合并的共享文件和撤回的补丁。其余仅由 4.5 引入的改动由 #463 记录，5.0 未变部分沿用前文和原有报告。

| 路径 | 同步前的 PR | 同步后的 PR | 相对 e8b6f19d 的增删 | 本轮处理与原因 |
| --- | ---: | ---: | ---: | --- |
| `.github/workflows/pr-test.yml` | ＋22 / −2 | ＋13 / −2 | ＋66 / −43 | 修改。保留 4.5 的 Rust 引擎、四分片与隔离族。另跑 5.0 的桥接和全部 Python 测试，过滤只对后续主套件生效。 |
| `.gitignore` | ＋19 / −0 | ＋19 / −0 | ＋10 / −0 | 修改。合并上游忽略项，继续隔离多个输出根。 |
| `AGENTS.md` | ＋16 / −0 | ＋16 / −0 | ＋1620 / −13 | 修改。保留 4.5 工程约定及 PetCore 文档指针。 |
| `README.md` | ＋2 / −0 | ＋2 / −0 | ＋9 / −4 | 修改。保留双方入口，让两版各自可查。 |
| `THIRD_PARTY_NOTICES.md` | ＋47 / −0 | ＋47 / −0 | ＋27 / −1 | 修改。合并上游许可内容，保留 5.0 的分发说明。 |
| `docs/INDEX.md` | ＋282 / −0 | ＋282 / −0 | ＋246 / −17 | 修改。保留主分支索引并更新本报告的 4.5 与预热回归摘要。 |
| `docs/ONEDIR_PACKAGING.md` | ＋127 / −0 | ＋138 / −3 | ＋372 / −22 | 修改。说明仓库提供的助手技能、独立输出与两个 Windows 构建的校验入口，更新安装向导位置。 |
| `docs/PETCORE-ARCHITECTURE-MAP.md` | ＋489 / −0 | ＋489 / −0 | ＋1 / −1 | 修改。修正构建图中的向导链接，指向独立目录。 |
| `docs/PETCORE-ARCHITECTURE.md` | ＋541 / −0 | ＋541 / −0 | ＋3 / −3 | 修改。一并修正安装脚本和信任标记的来源。 |
| `docs/PETCORE-GUIDE.md` | ＋252 / −0 | ＋259 / −0 | ＋8 / −1 | 修改。补全两套构建命令、4.5 引擎前提与共享素材范围。 |
| `docs/PETCORE-LOG-INDEX.md` | ＋288 / −0 | ＋297 / −0 | ＋9 / −0 | 修改。登记 L252 至 L260，按关键词可查。 |
| `docs/PETCORE-LOG.md` | ＋8221 / −0 | ＋8273 / −0 | ＋52 / −0 | 修改。记录对齐、线程归属、后端校验、Qt 事件、独立测试、表情说明、安装入口及仓库守卫的依据。 |
| `docs/PETCORE-MOD-DEVELOPMENT.md` | ＋730 / −0 | ＋730 / −0 | ＋1 / −1 | 修改。在第三方扩展说明中标明官方安装入口。 |
| `docs/PETCORE-MOD-FORMAT.md` | ＋857 / −0 | ＋858 / −0 | ＋3 / −2 | 修改。记录默认表情说明与用户清单的位置，更新附加组件的安装入口。 |
| `docs/PETCORE-POSIX.md` | ＋176 / −0 | ＋179 / −0 | ＋3 / −0 | 修改。明确 POSIX 构建也只读取约定的公共素材。 |
| `docs/PETCORE-ROADMAP.md` | ＋583 / −0 | ＋583 / −0 | ＋1 / −1 | 修改。修正安装需求指向的脚本路径。 |
| `docs/PETCORE-SPEC.md` | ＋1416 / −0 | ＋1416 / −0 | ＋1 / −1 | 修改。把安装目录约定链接到现用脚本。 |
| `docs/PR-REPORT-PETCORE-ISOLATION-2026-12-27.md` | ＋256 / −0 | ＋453 / −0 | ＋197 / −0 | 修改。保留历史实测，追加 4.5 集成、双包和完整门禁结果。 |
| `docs/SETTINGS-CHANGE-GATES.md` | ＋2 / −0 | ＋2 / −0 | ＋977 / −5 | 修改。保留 4.5 的设置变更规则和原有的 5.0 指针。 |
| `packaging/petcore/ChineseSimplified.isl` | 无 | ＋417 / −0 | ＋417 / −0 | 本轮新增。复用原翻译文件，5.0 脚本可按文件名加载。 |
| `packaging/petcore/petcore.iss` | 无 | ＋260 / −0 | ＋260 / −0 | 本轮新增。修正两层相对路径，继续支持指定输入输出及未勾选时跳过扩展。 |
| `packaging/petcore/trust_marker.txt` | 无 | ＋3 / −0 | ＋3 / −0 | 本轮新增。原样保留标记，供安装向导随选用的官方扩展写入。 |
| `petcore/AGENTS.md` | ＋1025 / −0 | ＋1025 / −0 | ＋2 / −2 | 修改。更新涉及目录页和 OCR 任务的安装脚本位置。 |
| `petcore/README.md` | ＋252 / −0 | ＋252 / −0 | ＋1 / −1 | 修改。将可选扩展的任务列表指向新入口。 |
| `petcore/assets/big_blue_fat_fish/meme-manifest.json` | 无 | ＋149 / −0 | ＋149 / −0 | 本轮新增。原样保留 24 张图的标注，随 5.0 私有资源分发。 |
| `petcore/media/codecs/webm_clip.py` | ＋3026 / −0 | ＋3046 / −0 | ＋63 / −43 | 修改。冷探测只持路径和弱引用，结果回 GUI 线程，防止后台销毁播放器。 |
| `petcore/mods/meme_images.py` | ＋443 / −0 | ＋451 / −0 | ＋11 / −3 | 修改。默认图片使用私有清单，非默认目录保留相邻清单与覆盖规则。 |
| `petcore/platform/bundle.py` | ＋135 / −0 | ＋140 / −0 | ＋8 / −3 | 修改。集中声明 4 个公共素材目录及图标，避开旧技能与本机文件，要求表情清单位于私有目录。 |
| `requirements.txt` | ＋2 / −0 | ＋2 / −0 | ＋3 / −3 | 修改。沿用 4.5 依赖并保留 Windows SAPI 直接使用的 comtypes 声明。 |
| `scripts/build_petcore.ps1` | ＋351 / −0 | ＋341 / −0 | ＋10 / −20 | 修改。校验源文件后才转帧，检查冻结包后才签名，缺件时中止，调用专属安装入口。 |
| `scripts/build_petcore_posix.py` | ＋311 / −0 | ＋311 / −0 | ＋1 / −1 | 修改。添加文件时保持其父目录，确保图标仍在 assets 下。 |
| `scripts/prepare_petcore_assets.py` | ＋82 / −0 | ＋87 / −0 | ＋9 / −4 | 修改。只复制约定素材并保留子目录结构，按选择表单独准备帧。 |
| `scripts/smoke_petcore_webkit.py` | ＋145 / −0 | ＋145 / −0 | ＋1 / −1 | 修改。探针文件由脚本现场创建，标注其相对入口属于运行时数据。 |
| `scripts/source_manifest.py` | 无 | ＋1 / −1 | ＋557 / −0 | 上游新增。从 4.5 源码清单中排除 dist-petcore，避免把构建顺序写进摘要。 |
| `scripts/verify_petcore_presentmon.py` | 无 | ＋23 / −0 | ＋23 / −0 | 本轮新增。5.0 校验值取自本版 FPS 模块，复用只读的文件检查函数。 |
| `tests/conftest.py` | ＋2 / −0 | ＋6 / −1 | ＋92 / −13 | 修改。仅在源码树含 PetCore 时加载离线语音夹具，让旧版单独导出后也能收集测试。在文件尾载入，避免改变既有取证行号。 |
| `tests/petcore_mod_entries.py` | 无 | ＋7 / −0 | ＋7 / −0 | 本轮新增。集中保存五种重复的 Mod 入口，注明其单冒号是协议组成部分。 |
| `tests/product_e2e_baseline.json` | 无 | ＋21 / −0 | ＋2877 / −0 | 上游新增。登记此次新增的 15 个可静态识别的面板和进程用例。 |
| `tests/test_examples_static_checks.py` | 无 | ＋8 / −3 | ＋342 / −0 | 上游新增。保留所有 JSON、链接和推送检查，避免用 4.5 配置清洗器解析 5.0 的清单与资源。 |
| `tests/test_petcore_ai_browser_mod.py` | ＋325 / −0 | ＋326 / −0 | ＋3 / −2 | 修改。浏览器扩展的入口加载和清单断言共用包级工厂样例。 |
| `tests/test_petcore_ai_mod.py` | ＋1703 / −0 | ＋1704 / −0 | ＋3 / −2 | 修改。聊天扩展的两次独立载入使用相同的包级工厂标识。 |
| `tests/test_petcore_ai_startup.py` | ＋451 / −0 | ＋452 / −0 | ＋2 / −1 | 修改。启动检查使用聊天包入口，避免把清单值当作源码符号。 |
| `tests/test_petcore_candidate_packaging.py` | ＋323 / −0 | ＋379 / −0 | ＋59 / −3 | 修改。更新安装向导测试路径。验证素材隔离、CI 过滤范围和后端两次校验，在无旧版子进程中检查真实文件、缺失和截断。 |
| `tests/test_petcore_chime_mod.py` | ＋506 / −0 | ＋507 / −0 | ＋2 / −1 | 修改。时钟扩展声明与包级入口对照，保留清单校验。 |
| `tests/test_petcore_distribution_contracts.py` | ＋211 / −0 | ＋212 / −0 | ＋2 / −1 | 修改。分发合约的扩展示例使用工厂文件入口。 |
| `tests/test_petcore_divination.py` | ＋142 / −0 | ＋143 / −0 | ＋2 / −1 | 修改。占卜样例从原扩展包加载同一个工厂。 |
| `tests/test_petcore_divination_runtime.py` | ＋306 / −0 | ＋310 / −0 | ＋9 / −5 | 修改。记住本例的签卡，仅派发它们的销毁事件。入口改用同值的清单样例。 |
| `tests/test_petcore_dlc_installers.py` | ＋508 / −0 | ＋509 / −0 | ＋5 / −4 | 修改。四个下载资源测试使用相同的包级 create 入口。 |
| `tests/test_petcore_dlc_ui.py` | ＋939 / −0 | ＋940 / −0 | ＋3 / −2 | 修改。两个可安装资源的测试包复用入口样例。 |
| `tests/test_petcore_example_mods.py` | ＋91 / −0 | ＋93 / −0 | ＋5 / −3 | 修改。按目录枚举所有示例清单，检查 ID、功能类型和入口，保留原有加载与安装回归。 |
| `tests/test_petcore_extensions_nav.py` | ＋514 / −0 | ＋515 / −0 | ＋2 / −1 | 修改。导航试验用的扩展声明引用工厂文件样例。 |
| `tests/test_petcore_feature.py` | ＋136 / −0 | ＋137 / −0 | ＋5 / −4 | 修改。分别复用根文件和包级入口，继续验证错误处理与包内导入。 |
| `tests/test_petcore_festival.py` | ＋139 / −0 | ＋140 / −0 | ＋2 / −1 | 修改。节日扩展加载的工厂值沿用公共样例。 |
| `tests/test_petcore_festival_calendar.py` | ＋420 / −0 | ＋421 / −0 | ＋2 / −1 | 修改。日历测试保持原节日扩展路径，工厂值与节日加载一致。 |
| `tests/test_petcore_frameseq_clip.py` | ＋84 / −0 | ＋94 / −0 | ＋14 / −4 | 修改。在本文件构造迟到的退役确认，脱离旧版辅助文件后仍可验证。 |
| `tests/test_petcore_installer.py` | ＋144 / −0 | ＋159 / −0 | ＋20 / −5 | 修改。新回归覆盖构建入口、默认输入输出、图标、翻译与信任标记。入口改用同值的清单样例。 |
| `tests/test_petcore_installer_mods_opt_in.py` | ＋123 / −0 | ＋123 / −0 | ＋1 / −1 | 修改。在迁移后的脚本验证勾选任务与扩展目录对应。 |
| `tests/test_petcore_loader.py` | ＋181 / −0 | ＋182 / −0 | ＋2 / −1 | 修改。加载器测试通过常量填充扩展入口，避免将相对路径误判为仓库引文。 |
| `tests/test_petcore_manifest.py` | ＋265 / −0 | ＋266 / −0 | ＋4 / −3 | 修改。复用正常入口，非法绝对路径保留独立样例及行内说明。 |
| `tests/test_petcore_market_install.py` | ＋532 / −0 | ＋533 / −0 | ＋4 / −3 | 修改。三个扩展市场的模拟清单共用工厂值，版本与执行模式保持独立。 |
| `tests/test_petcore_market_ui.py` | ＋384 / −0 | ＋385 / −0 | ＋2 / −1 | 修改。市场面板沿用工厂文件样例，识别为扩展数据。 |
| `tests/test_petcore_meme_images.py` | ＋149 / −0 | ＋168 / −0 | ＋19 / −0 | 修改。覆盖内置图集与用户同名目录，防止自定义图集被内置描述覆盖。 |
| `tests/test_petcore_mods_reload.py` | ＋218 / −0 | ＋220 / −0 | ＋17 / −15 | 修改。定时器的排队调用只发给调度桥，保留所有者取消与剩余定时器断言。入口改用同值的清单样例。 |
| `tests/test_petcore_mods_trust.py` | ＋131 / −0 | ＋132 / −0 | ＋2 / −1 | 修改。信任边界测试复用包级工厂值，保留真实信任文件判定。 |
| `tests/test_petcore_posix_packaging.py` | ＋210 / −0 | ＋214 / −0 | ＋5 / −1 | 修改。固定公共目录和图标的相对路径，拒绝整体引入 assets，检查表情清单归属。 |
| `tests/test_petcore_reminder_layout.py` | ＋51 / −0 | ＋52 / −0 | ＋2 / −1 | 修改。提醒布局样例使用待办扩展的包级工厂。 |
| `tests/test_petcore_sac_signing.py` | ＋55 / −0 | ＋55 / −0 | ＋1 / −1 | 修改。从独立入口检查签名开关和卸载器约定。 |
| `tests/test_petcore_self_talk.py` | ＋820 / −0 | ＋821 / −0 | ＋2 / −1 | 修改。自语扩展测试使用工厂文件样例。 |
| `tests/test_petcore_setup_sync.py` | ＋115 / −0 | ＋115 / −0 | ＋1 / −1 | 修改。迁移检查路径，保留升级同步断言。 |
| `tests/test_petcore_souvenirs.py` | ＋324 / −0 | ＋330 / −0 | ＋8 / −2 | 修改。只销毁本例窗口、会话和按钮，并检查会话和按钮均失效。 |
| `tests/test_petcore_todo.py` | ＋125 / −0 | ＋126 / −0 | ＋2 / −1 | 修改。待办模块工厂加载与布局测试共用同一声明。 |
| `tests/test_petcore_todo_runtime.py` | ＋132 / −0 | ＋133 / −0 | ＋3 / −2 | 修改。只向当前待办面板派发退出事件，保留重复开关后的状态断言。入口改用同值的清单样例。 |
| `tests/test_petcore_travel_mod.py` | ＋1042 / −0 | ＋1043 / −0 | ＋3 / −2 | 修改。在新脚本核验旅行扩展的可选任务。入口改用同值的清单样例。 |
| `tests/test_petcore_url_install.py` | ＋568 / −0 | ＋569 / −0 | ＋2 / −1 | 修改。从 URL 安装的清单沿用包级 create 样例。 |
| `tests/test_petcore_webm_metadata.py` | 无 | ＋100 / −0 | ＋100 / −0 | 本轮新增。三个冷缓存进程用例，覆盖释放、关闭后保留、继续播放及第二个播放器复用缓存。 |
| `tests/test_product_e2e_manifest.py` | 无 | ＋1 / −1 | ＋247 / −0 | 上游新增。仅同步工具生成的规模和日期注释，保留所有判据。 |
| `tests/test_source_manifest.py` | 无 | ＋2 / −0 | ＋612 / −0 | 上游新增。在输出根和工作目录各放一个生成文件，防止清单再次吸收它们。 |
| `tests/test_sprite_sound.py` | 无 | ＋3 / −3 | ＋48 / −6 | 上游新增。只修正三处历史注释，指定 2786c15 的文件与行号，避免两个 window.py 混淆。 |
| `assets/big_blue_fat_fish/meme-manifest.json` | ＋149 / −0 | 无 | ＋0 / −149 | 撤回新增文件。移出公共目录，防止 4.5 收到专供 5.0 的表情说明。 |
| `packaging/ChineseSimplified.isl` | ＋417 / −0 | 无 | ＋0 / −417 | 撤回新增文件。中文翻译随 5.0 向导移至同一子目录。 |
| `packaging/petcore.iss` | ＋260 / −0 | 无 | ＋0 / −260 | 撤回新增文件。移除根目录的第二个脚本，保留 4.5 的通用入口。 |
| `packaging/trust_marker.txt` | ＋3 / −0 | 无 | ＋0 / −3 | 撤回新增文件。移动官方扩展信任标记，保持相邻查找。 |
| `pet/app.py` | ＋2 / −1 | 无 | ＋305 / −3075 | 恢复主分支。冲突。保留 4.5 窗口清理服务，不在旧入口再加回调。 |
| `pet/chat/memory.py` | ＋1 / −1 | 无 | ＋1748 / −57 | 恢复主分支。冲突。保留 4.5 的记忆服务与时钟，避免重复修改归档时间。 |
| `pet/frameseq_clip.py` | ＋22 / −11 | 无 | ＋468 / −107 | 恢复主分支。4.5 已管理预取线程退役，5.0 的实现留在自身解码器中。 |
| `pet/frameseq_provision.py` | ＋1 / −1 | 无 | ＋139 / −12 | 恢复主分支。沿用 4.5 的像素转换与编码档，避免覆盖上游兼容处理。 |
| `pet/overlay_shell.py` | ＋2 / −1 | 无 | ＋456 / −1493 | 恢复主分支。保留 4.5 的菜单所有权处理。 |
| `pet/sprite_menu.py` | ＋2 / −1 | 无 | ＋1 / −2 | 恢复主分支。保留 4.5 的尺寸子菜单与父窗口生命周期。 |
| `tests/frameseq_retirement.py` | ＋20 / −0 | 无 | ＋0 / −20 | 撤回新增文件。移除 #471 引入的跨架构测试助手，将 5.0 的断言放回对应测试。 |
| `tests/pillow_helpers.py` | ＋7 / −0 | 无 | ＋0 / −7 | 撤回新增文件。撤回旧版 Pillow 兼容助手补丁，沿用主分支的像素读取口径。 |
| `tests/test_balance.py` | ＋9 / −9 | 无 | ＋56 / −11 | 恢复主分支。两处冲突。采用 4.5 最新节假日表及边界断言。 |
| `tests/test_ci_shards.py` | ＋16 / −0 | 无 | ＋0 / −16 | 撤回新增文件。4.5 自带跨平台分片与崩溃隔离覆盖，撤回旧分片断言。 |
| `tests/test_frameseq_alpha_floor.py` | ＋4 / −2 | 无 | ＋2 / −4 | 恢复主分支。沿用 4.5 透明度下限的逐像素校验。 |
| `tests/test_frameseq_clip.py` | ＋10 / −0 | 无 | ＋533 / −24 | 恢复主分支。保留 4.5 播放器退役测试，去掉对 5.0 测试助手的引用。 |
| `tests/test_frameseq_provision.py` | ＋3 / −1 | 无 | ＋139 / −5 | 恢复主分支。沿用 4.5 转帧产物的像素断言。 |
| `tests/test_frameseq_unblend.py` | ＋6 / −4 | 无 | ＋4 / −6 | 恢复主分支。沿用 4.5 去底色通用断言，撤回旧测试助手接入。 |
| `tests/test_frameseq_unblend_v3.py` | ＋8 / −6 | 无 | ＋6 / −8 | 恢复主分支。保留 4.5 对历史 v3 的像素回归。 |
| `tests/test_frameseq_unblend_v4.py` | ＋15 / −13 | 无 | ＋13 / −15 | 恢复主分支。保留 4.5 对已暂停 v4 实验的回归。 |
| `tests/test_memory_recall.py` | ＋11 / −0 | 无 | ＋57 / −27 | 恢复主分支。保留 4.5 的归档时间测试，不对旧调用位置打补丁。 |
| `tests/test_memory_trim.py` | ＋17 / −5 | 无 | ＋280 / −29 | 恢复主分支。用 4.5 自带的面板回收覆盖，撤回 4.4 的销毁夹具。 |
| `tests/test_quick_chat.py` | ＋35 / −15 | 无 | ＋79 / −63 | 恢复主分支。保留 4.5 快捷聊天的写入器与气泡清理测试。 |
| `tests/test_runtime_dependencies.py` | ＋16 / −1 | 无 | ＋7 / −18 | 恢复主分支。依赖检查与 4.5 的 PySide6 版本声明一致。 |
| `tests/test_settings_exit_lifecycle.py` | ＋65 / −0 | 无 | ＋0 / −65 | 撤回新增文件。保留 4.5 的关闭服务与窗口退出回归。 |
| `tests/test_sprite_menu.py` | ＋19 / −0 | 无 | ＋10 / −21 | 恢复主分支。保留 4.5 的子菜单回收测试，不重复加所有权断言。 |

### 构建隔离与回归

- 旧版仍由 `scripts/build_onedir.ps1` 构建。在 `28d4dc2f` 上，4.5 对 `assets/skills` 有本机依赖。干净导出时 PyInstaller 报找不到该目录，在独立构建树创建空目录后通过。第一轮测试包不携带助手技能。`c72535df` 已解决缺件，最新测试包随带 27 个技能。旧版源码清单测试先复现输出目录混入，排除 `dist-petcore` 后相关检查 99 通过、3 跳过。
- 5.0 保留共享角色、声音、聊天图片、彩蛋图片、图标、Hermes 桥及第三方二进制。两个构建脚本只读明确列出的素材，角色内部的相对路径与大小写保持原样。注入 `assets/skills/demo/SKILL.md` 和 `assets/local-only.txt`，Windows 暂存与 POSIX 资源测试先出现 2 个失败，收窄清单后 39 项通过。
- 无旧应用的导出树第一次走完整 Windows 流程，经过 38 段转帧后在 `scripts/verify_presentmon.py` 导入 `pet.island`，报 `ModuleNotFoundError: No module named 'pet'`。新增 2 个用例先失败。5.0 改为用自己的 `fps` 常量调用只读文件校验，提前检查源文件，再检查冻结目录。`python -E -S -X utf8 -m scripts.verify_petcore_presentmon <根目录>` 对真文件返回 0，对丢失和截断各返回 1。未启动 PresentMon 或 ETW，未验证真实游戏帧率。
- 无帧缓存套件初次运行到 91% 停滞。`uv tool run py-spy dump --pid <本次测试进程> --native` 显示主线程在 `QObject::connectImpl` 等待 `QBasicMutex`，`pet-warm-meta` 在 `QObject::~QObject` 等待 `PyGILState_Ensure`。释放及存活两种用例先复现后台持有对象和跨线程写入，再加入关闭后仍持有对象的用例。改为只在 GUI 线程解引用并检查清理状态。三例使用独立进程、同步事件和真实 FFmpeg。去掉旧版的测试助手后，帧序列迟到回执的断言也在独立目录中执行。
- `python -m pytest -q tests/test_assistant_pump_scope_guard.py` 先报 4 个 PetCore 测试文件共 8 处全局派发。改成只向本例的对象发送，原守卫 `3 passed`。用独立夹具检查抽签、定时器、待办、纪念品、打包及 FPS 探针六个测试文件，`98 passed in 21.74s`。
- 用 `git ls-tree -r -z --name-only 28d4dc2f` 给出的 2,753 个路径，从 #471 暂存区经 `git checkout-index --stdin -z --prefix=<新目录>/` 导出。`python -m pytest -q --collect-only tests/test_action_sound.py` 原先在加载夹具时报告 `No module named 'tests.petcore_pytest'`。按源码树选择夹具后收集到 43 项。运行该文件、`test_source_manifest.py` 和 `test_presentmon_packaging.py` 共 `126 passed in 10.22s`。
- `python -m pytest -q tests/test_examples_static_checks.py tests/test_petcore_example_mods.py` 原先把 `examples/petcore-mods/ai.agent/mod.json` 解释为 4.5 主配置。旧版的配置清洗只针对对应示例，5.0 用真实加载器校验 13 份示例清单。所有示例仍做 JSON 解析和 Markdown 链接检查。结果从 `1 failed, 52 passed` 变为 `53 passed in 3.42s`。夹具新增一次目录检查，配置检查按路径分类，5.0 的清单断言由 10 份增加到 13 份，均只在测试中执行。
- 4.5 的原守卫要求 `packaging/` 下只有 `dsh-pet.iss`。原入口并存时报错。新增的 5.0 路径回归也先复现失败。将向导、中文翻译和信任标记移到 `packaging/petcore/`，调整图标、输入输出和 13 组可选扩展的相对路径。`python -m pytest -q tests/test_installer_variants.py tests/test_petcore_{installer,installer_mods_opt_in,candidate_packaging,sac_signing,setup_sync,travel_mod}.py` 结果为 `146 passed in 95.02s`。本机 Windows PowerShell 使用 CP936 输出错误信息，测试进程用 `PYTHONUTF8=0` 读取子进程管道。默认 UTF-8 错读时留下了 `UnicodeDecodeError`，未修改 OS 或旧版测试。
- 分别在共仓和无 5.0 的两个来源打包 4.5。对比 PyInstaller 归档和 SHA256 后发现 636 个应用模块、DSH 文件一致，共仓多带了一份 `assets/big_blue_fat_fish/meme-manifest.json`。将其移入 `petcore/assets/` 下同名目录。表情与打包回归由 2 例失败变为 129 项通过。

- 4.5 的流程清单按文件扫描真实面板和进程调用。两个守卫在首次检测时指出 3 个新增文件。用 `python -B -m tests.product_e2e_manifest --update` 生成差异，逐个复核了 `ThanksPanel` 13 项、`DownloadPanel` 1 项以及独立元数据子进程 1 项。变更只增加这 15 个名称，基线从 314 个文件 2,226 项到 317 个文件 2,241 项。运行 `python -m pytest -q tests/test_product_e2e_manifest.py tests/test_real_e2e_manifest.py` 得到 `25 passed in 93.17s`。该清单用于共仓测试，并不进入 4.5 应用。
- 引用守卫最初报告 54 处漂移。48 处为扩展包单冒号协议数据，将反复出现的 5 个值集中维护。对 26 个测试文件按 `ast.parse` 还原常量与新增导入，逐文件比对 `ast.dump`，结果完全一致。保留两处现场文件及非法输入的原始示例并在行内注明用途。另两处由夹具插入位置改变导致，调整夹具登记位置后恢复。其余四处是历史声音契约，按 `git show 2786c15:pet/window.py` 对照原文件后写明版本与行号。未修改两个扫描器。运行 `test_reference_citations.py`、`test_sprite_sound.py` 和 `test_assistant_pump_scope_guard.py` 得 `63 passed in 45.57s`。独立运行引用入口的 26 个 PetCore 测试文件得 `449 passed in 48.74s`。


### 性能分析

本机 Windows 11 x64（build 26300），Ryzen 7 H 255 W，16 个逻辑处理器。Windows 构建用 Python 3.12.10、PyInstaller 6.22.3，线程与测试用 Python 3.13.17、PySide6 6.12.1。以下脚本均为本机临时量测，方法和测量边界如下。构建、测试有并行负载，数字不用于判断微小速度差。

| 测量 | 原路径 | 本轮路径 |
| --- | ---: | ---: |
| 每次冷调用 `duration()` 返回的中位数 | 413.05 µs | 466.10 µs |
| 发起请求到元数据送达的中位数 | 121.606 ms | 117.679 ms |
| 由 GUI 线程写入精确帧数 | 0 / 12 | 12 / 12 |
| 缓存就绪后成对读帧数和时长的中位数 | 430.092 ns | 410.125 ns |
| 12 个播放器依次清理后的进程 RSS 变化 | +1.01 MiB | +1.15 MiB |
| Windows 后端单次只读校验的中位数 / 所见峰值工作集 | 134.583 ms / 22.65 MiB | 137.410 ms / 23.43 MiB |
| 公共素材快照文件数 / 中位数 | 154 / 130.29 ms | 152 / 131.51 ms |
| 4.5 源码清单条目数 / 中位数 / 峰值工作集 | 4,019 / 2.703 s / 33.18 MiB | 3,550 / 2.448 s / 30.91 MiB |

- `python .scratch/benchmeta45.py <源码目录>` 分别导入修复前后版本。每版把最小的 198,937 字节 WebM 复制成 12 个新路径。用 `perf_counter_ns` 测首次调用，在精确帧数写入点记录线程，排队通知 Qt 事件循环结束。每个播放器交付后执行 20,000 次 `frameCount()` 和 `duration()`，取每轮均摊值的中位数。两边最终残留的 `pet-warm-meta` 线程均为 0。RSS 是短程整进程读数，无法据此推断长期内存趋势。
- 命中缓存后的读取不创建弱引用和回调。未命中时每个实例至多发起一次后台探测。成功后新增一个向已有 Qt 事件队列的投递，闭包只保留结果和弱引用。由 Qt 负责唤醒事件循环，沿用已有线程、FFmpeg 进程、文件状态检查与缓存读写。没有新轮询、网络请求、常驻线程或附加媒体文件。
- `python .scratch/benchpresent45.py` 使用 Python 3.12 的实际解释器，交替各启动 12 个进程，分别执行 `scripts/verify_presentmon.py --path <文件>` 和 `-m scripts.verify_petcore_presentmon <根目录>`。计时含启动与退出，以 psutil 采样峰值工作集。两端都校验同一个 980,320 字节官方程序。正常构建各读源文件和冻结副本一次，校验时没有网络访问或采集会话。新顺序让坏源文件在 38 段转换前就被发现。
- `python .scratch/snapshot-perf45.py` 交替调用 `scripts.build_petcore_posix.source_snapshot` 各 3 次。输入为含两个探针文件的导出树。进程峰值 26.21 MiB，只排除了注入的两项。该项测的是 Windows 上运行的清单函数。
- `python .scratch/manifest45.py` 在同一带有 5.0 目录包的构建树上，前后各调用 3 次 `scripts.source_manifest.build_manifest(Path.cwd())`。跳过目录后读入的 5.0 生成文件从 469 变为 0。清单和素材筛选只在构建或验证时读取文件，无应用稳态路径。测试中的定向派发仅由测试调用。

- `python .scratch/45-meme-perf.py` 在同一台机器分别对迁移前后的图集做 10 轮，每轮读取 100 次。构建一次内置图集的中位耗时由 579.09 µs 变为 768.10 µs。进程 RSS 增量为 0.078 / 0.102 MiB，峰值为 25.242 / 25.504 MiB。24 张图片的名称、说明、标签和关键词的 SHA256 都是 `4478953bfd8ee3f2ee2c36d09c7659023466d3d04f15a22971bfd2cf4e44d1ba`。每次列图集时定位一次私有资源目录，仍读取一份同样大小的 JSON。常驻动画没有新步骤，未新增写盘、网络调用、定时器、线程或子进程。更改安装文件的相对路径只在构建时生效。

### 实机运行记录

下面两次构建来自 `28d4dc2f` 对齐后的第一个候选快照，记录当时缺少技能目录时的行为。

- 4.5 的 Harness 源码固定在 `ae50c45283e2452d53a057c8099f7f6dda56fd3a`，本机独立编译的 `pet-harness.exe` SHA256 为 `d70b97d876dba5ddeb5201c3d7f6ec9636522a6ff5b887e05a26ce1f69fb5d6c`。设置 `PET_HARNESS_SOURCE`，备齐 106 段缓存及空技能目录后运行 `pwsh -NoProfile -File scripts/build_onedir.ps1 -Variant webm-chat -SkipZip`。一次构建用时 394.59 秒，日志含 `[smoke] --settings window appeared after 2.9s` 和 `[smoke] --settings started OK`。
- 运行 `python scripts/source_manifest.py verify --manifest <清单> --root <对应构建来源>` 两次。`_internal/dsh-pet.source-manifest.json` 的 3,548 项、`_internal/bin/pet-harness.source-manifest.json` 的 4,711 项均返回 `treeVerified=true`。清单来自构建时的源码快照。后续 5.0 的独立修复不改变本次 4.5 包中的引擎和应用代码。整仓来源清单保留 369 个 `petcore/` 路径和相应摘要，每项只有 `path` 与 `sha256` 两个字段。这些是追溯元数据，目录包没有引入相应模块。

- 5.0 单独导出 590 个跟踪文件。清单见[候选构建](PETCORE-GUIDE.md#候选构建)。源码树没有 `pet/`、旧 DSH、Harness 或预生成帧，还额外放入前述两个不应随包的测试文件。运行 `pwsh -NoProfile -File scripts/build_petcore.ps1 -Clean -PythonPath <解释器> -OutputRoot <同一构建树>/dist-petcore`，用时 1,589.88 秒。输出 `WebP sequences: 0 cached, 38 converted`、`confirmed shenshen playback: 38 WebP sequences, 68 WebM clips` 及 `strict=True`。`check.json` 的 `problems` 为空。
- `python .scratch/verify-final45.py` 用 PyInstaller 的 `CArchiveReader` 比对 EXE 内 WebM 类与源码重新编译得到的指令、名称和常量，旧 EXE 无 `_warm_meta` 被识别，最终 EXE 匹配修复后的版本。`python .scratch/audit-45.py` 检查双方 PYZ、DSH 源文件、音效、后端与帧数。额外的两个测试文件均未进入 5.0。再次校验 4.5 源清单，仍为 `008bab0c8a1876e52701053381ad0b96cd21aa6889a0caa3b1edae8d5d641dcb`，4.5 便携 ZIP 摘要不变。
- 两份 DSH 桥现在都是 2.0.0，5 个源码文件各自与对应目录逐字节一致。4.5 另外校验生成的 4 项打包摘要。两版仍使用同一外部 DSH 插件标识，安装时会切换来源。本次未改动真实 DSH 配置，未安装插件或服务。

| 目录包 | PYZ 内 `pet` / `petcore` | 随包动画 | 目录 / ZIP 大小 | ZIP 文件数 |
| --- | ---: | --- | ---: | ---: |
| `dist-onedir/dsh-pet-standalone-webm-chat` | 636 / 0 | 4.5 默认裁剪后 11 个原片，11 组共 2,651 帧 | 600.3 / 357.82 MiB | 3,858 |
| `dist-petcore/dsh-pet-core` | 0 / 336 | 保留 106 个原片，38 组共 9,158 帧 | 1,040.1 / 774.84 MiB | 9,846 |

- `python .scratch/pack-45.py onedir` 和 `python .scratch/pack-45.py petcore` 只打包各自的应用目录，排除工作目录和 Python 缓存，检查 ZIP 的 CRC、路径与 EXE 内容。4.5 的 `dsh-pet-standalone-webm-chat-portable.zip` SHA256 为 `ed5319fb69ae7255a140190bc4a1bd158d81161984a2d7f06ae38a003d94fa87`，5.0 的 `dsh-pet-core-portable.zip` 为 `796587f247ab213ff36c825d9df6ba3c11cabb78ee0be720ffbd01d056d9af78`。
- `python .scratch/isolated_desktop.py <构建树>/.scratch/check-zip.ps1` 在 Windows 隔离桌面使用真实 Qt 插件，分别解压后用同一个空临时用户目录启动。真实顶层窗口首次可见时间为 5.0 的 0.89 秒（461 × 259）和 4.5 的 1.76 秒（1,536 × 912），各 1 次。两边同时可见。5.0 生成 `config.json` 与 `petcore.lock`，4.5 在自己的目录生成 `config-slot-0.json` 与 `overlay-instance.lock`。输出 `concurrent windows and separate profiles OK`，结束测试后两边剩余子进程均为 0。这里检查的是窗口可见性和目录隔离，没有进行人工交互验收或真实关机。未签名、未制作安装器、未原生打包 macOS 与 Linux。

### 独立构建对照

- 将 `git ls-tree -r --name-only 28d4dc2f` 对应的源文件单独导出，再用同一套 PyInstaller、Rust 后端和 106 组帧缓存构建一次。两边使用空技能目录。对照树的 4.5 构建耗时 339.4 秒，移出表情说明后共仓再构建用时 379.22 秒，程序和设置窗口分别在 2.6 秒、2.4 秒可见。
- `python .scratch/audit-control-final.py` 比较两个 `PYZ.pyz` 中所有 `pet` 模块，按相对路径和 SHA256 比对素材、DSH 桥和后端。记录为 `pet modules 636 different 0`、`assets 2718 2718 0`、`integrations/dsh-pet-bridge 6 6 0`、`resources/presentmon 2 2 0`。两个 Harness 摘要一致。整仓清单有 3,550 条，含 370 条 PetCore 源码路径摘要，单独导出的清单为 2,570 条，含 0 条 PetCore 路径。

### 合仓后的 PetCore 验证（含主线技能，2026-12-27）

以下记录以 `c72535df` 为主线基准。上面的无技能构建留作历史对照。Windows x64 上脚本和检查均在单独工作目录执行。未签名、安装或上传二进制产物。

- Python 3.13.17、PySide6 6.12.1，运行 `python -m pytest -q --noconftest -p tests.petcore_pytest tests/test_petcore_*.py`，测试文件由 shell 展开。合仓树得到 `3766 passed, 4 skipped in 455.37s`。剥离旧引擎、旧桥、共仓夹具与本地帧缓存后独立导出 2,263 个文件，得到 `3766 passed, 4 skipped in 374.89s`。JUnit 用例名和收集清单逐项一致。Windows 隔离桌面用原生 Qt 补跑窗口层级用例，`1 passed in 4.42s`。另 3 项要求 X11 或 Cocoa，本机不具备相应桌面。
- 16 个低优先级计算进程下连续三轮，起始 CPU 采样均为 100%。每轮用 Python 3.11 和 3.13 分别运行上述隔离命令，范围为 WebM 元数据、动画、窗口、会话、扩展、安装和打包等 23 个文件，每次 190 项全过。按轮次的 3.11 / 3.13 耗时分别为 60.58 / 69.26、52.79 / 36.19、51.23 / 35.34 秒。负载进程残留 0。两套 `node --test` 桥接检查分别通过 27、63 项，两次 `verify_import.mjs` 通过。
- 全仓收集 28,063 项。`python scripts/ci_shards.py` 的四片首轮日志是 `passed=24117 failed=48 skipped=57 missing_reports=0`，隔离族 3 项通过。逐项核对 24,225 条启动记录，另跑 41 项 WebM 和 27 项低优先级预热，连同 PetCore 的 3,770 项，与收集清单无遗漏、无重复。通过清单、引用和 Qt 夹具修复，以及 Windows 短临时路径、长路径专用目录、解释器和 PowerShell 编码对照，原 48 个失败节点均有后续通过的 JUnit 记录。重跑整套时本地临时路径参数被转义到仓库内，触发 4.5 的工作区保护，已中止并改用仓库外目录复测。此处仅报告分批覆盖及定向复测，完整集成结果见 PR 自动检查。
- `pwsh -File scripts/build_petcore.ps1 -Clean -OutputRoot <新目录> -PythonPath <构建解释器>` 从空帧缓存构建 5.0，用时 1,499.81 秒。`--check --strict` 的问题列表为空，38 组无损帧序列共 9,158 帧，另 68 段使用 WebM。以 `CArchiveReader` 读取成品，336 个 PetCore 模块、0 个旧版模块，未带入助手技能和 Harness。解码、表情和打包模块的指令与源码编译结果匹配。
- 在相同构建环境中比对主线独立包与共仓 4.5 包，636 个旧版模块、6 项 DSH、2 项后端文件和 Harness 摘要相同。3,119 份素材只有 `assets/characters/shenshen/videos/move_strides.json` 不同。共仓版本为左转奔跑增加 `segments`（0、56、104、240），移除此字段后逐项相等。主线技能 401 个文件均一致。此处只验证包内容，不认定所有旧版交互已验收。
- 对两个便携 ZIP 校验 CRC、路径与 EXE 后解压，在同一 Windows 隔离桌面、同一空用户目录并发启动。5.0 有 9,846 个文件，774.84 MiB，SHA256 `2853b6a0b6b85b2019a7874dc70f16738e7e1b52e458232d1ea7c4e163688f61`。4.5 有 4,258 个文件，359.34 MiB，SHA256 `404bd25ea29d60050e772b21dd02d35ec73f11d4f9d17e8226e4784c6f8f5aa1`。窗口分别在 1.32 秒与 1.84 秒可见，各测一次。输出 `concurrent windows and separate profiles OK`，配置和进程锁各自独立，结束后残留子进程均为 0。
- 对比 12 月 21 日帧缓存，同一批 38 段原片的 SHA256、帧数和帧率一致。WebP 从 Q70 v5 变为无损 v6，帧目录从 130,423,396 增至 514,517,372 字节，增加 366.30 MiB。本轮保留现有编码。以上测量的是便携 ZIP 和目录，不推算 Setup 大小。
