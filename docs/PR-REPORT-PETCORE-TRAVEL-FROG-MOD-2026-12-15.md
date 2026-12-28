# PR 报告：旅行青蛙玩法插件（`fun.travel` v2.0.0：手绘小屋大厅、家具玩具互动、三叶草/杂货/福引摇奖、桌边留粮、10 位团子 AI 娘上门做客与 30 种奇遇明信片）

> **基线**：`174a6814`（`feat/petcore-vpet-architecture`）
> **分支**：`feat/petcore-vpet-architecture`　**日期**：`2026-12-15`
> **范围**：功能扩展 `examples/petcore-mods/fun.travel/`（14 个源码/清单/词库文件 + 58 张随包 WebP 美术素材）、1 个测试文件、4 处打包/清单接线与 3 处日志索引文档（零修改 `petcore/` 核心代码）
> **关联**：[`PETCORE-MOD-FORMAT.md`](PETCORE-MOD-FORMAT.md)、[`PETCORE-LOG.md`](PETCORE-LOG.md)（`L212`、`L213`、`L214`、`L215`、`L216`）、[`../examples/petcore-mods/README.md`](../examples/petcore-mods/README.md)

## 一、核心特性

为 `petcore` 新增一款零 Core 侵入、开箱即玩的官方随附功能扩展 **`examples/petcore-mods/fun.travel`**（中文名：**旅行青蛙**，主浮窗：**旅行手账**），严格留在项目路径下，不向 C 盘安装，不污染 Core `config.py` / `settings_schema.py`：

| # | 能力 | 说明 |
|---|---|---|
| 1 | **手绘小屋大厅与真实动画肥鱼（`TravelRoomCanvas` + `RoomSpritePlayer`）** | 吸收《旅行青蛙》《旅行青蛙：中国之旅》与《猫咪后院》经典设计，新增默认首页「小屋」：手绘日夜两套小屋底图（按本机时间自动切换，支持手动日夜预览），通过 `ResourcesPort.bundle_path` 零侵入复用项目现成 **31 套 `shenshen` 透明帧动画**（走路/踏步/奔跑、吃午餐/冰淇淋/大闸蟹/Token、玩小汽车/魔方/三球抛接/五子棋、写代码/写福字、打盹、女仆舞/宅舞、戳她咯咯笑/挥手），15fps 定时仅在小屋页可见时运转，切页或关窗即零后台开销。 |
| 2 | **7 透视槽位 · 18 件家具玩具与明信片墙** | 实图校准 7 个自然点位（地毯玩具、餐桌美食、书桌角、休息软窝、墙面挂画、窗台摆件、角落大件），5 件基础家具免费自带、10 件杂货铺三叶草可购、3 件福引金球传说限定；摆上不同家具/玩具会直接驱动肥鱼跑过去播放对应动画与气泡，墙面原木/鎏金相框实时挂出你收藏的旅行明信片。 |
| 3 | **窗台三叶草/金四叶草、杂货铺与 5 券福引摇奖** | 窗台花槽按时间惰性长出最多 20 株三叶草（点击或按住拖扫连收 + 一键全收），8% 概率变异为金闪闪四叶草护身符；基础零食护身符永久免费保底不卡出门，三叶草用于解锁家具玩具、特供便当（星空蛋包饭/大闸蟹便当）与 4 种定向车票；旅行与访客回礼攒满 5 张抽奖券可摇复古福引机（白/蓝/绿/金四色球，8 抽必出金球限定家具保底）。 |
| 4 | **桌边留粮（佛系自动出行）+ 10 位透明团子 AI 娘上门做客 + 12 项称号** | 在出发页可将当前行囊摆上小屋餐桌留粮，肥鱼逛够后会自己背着溜出去玩（清空餐桌则安心宅家）；10 位透明底坐垫团子 AI 娘（按 ZipZipPipe 官方三视图 / 这个刀子真甜 / KnowYourMeme 终末地企鹅与四脚 Doro 校对）会不定期坐在门口软垫做客，可用旅途带回的特产柜库存招待换取三叶草、抽奖券与好感度（绝不删除永久纪念品图鉴）；内置 12 项旅途称号支持佩戴与温和加成。 |
| 5 | **30 种奇遇目的地与 90 篇离线 + 可选 LLM 明信片** | 保留完整 v1.1 奇遇库：10 位 AI 娘单人串门、7 场鲸鱼娘/AI 娘/全员聚会组合、5 篇 AI 圈大佬善意趣事（梁文峰、奥特曼、达里奥、三 CEO 圆桌、算力夜市）与 8 篇《明日方舟》感人名场面旁观见证（特蕾西娅、霜星、爱国者、孤星、Ace、罗德岛甲板、尘影余音、长夜临光）；90 篇离线精编来信 + 51 条回访台词 + 可选 `HostPorts.api.stream_chat` 人设现写与记忆/语音联动。 |
| 6 | **五页响应式手账 UI（`TravelJournalDialog`）** | `小屋` / `出发` / `杂货` / `明信片` / `图鉴（邮戳·称号簿·特产柜）` 5 页清晰分区，支持浅色暖米纸风 / 深色静谧手账风、440×540 窄窗零横向溢出与全页完整纵向滚动。 |

**红线 / 不变量**：
- `host/{catalog,engine,home_engine,store,llm,runtime}.py` 严格零顶层 `PySide6` 导入、零网络库导入、零 `petcore.{net,api,account,platform,ui}` 导入；`host/{panel,room_canvas,frameseq_player}.py` 仅复用 `PySide6` 与 `petcore.ui.settings.style`（通过 `tests/test_petcore_architecture.py` AST 守卫）。
- 插件全部运行期状态（`preferences.json`、`state.json`、`postcards.json`、`covers/`）原子写盘于 `<data_root>/feature-data/fun.travel/`，绝不写回插件源目录；旧版 v1.1.0 `state.json` 无损平滑迁移至 v2.0.0。
- 安装器接线 `mod_travel` 默认 `Flags: unchecked`（通过 `tests/test_petcore_installer_mods_opt_in.py` 守卫），且包内仅含白名单路径（`mod.json`、`host/**/*.py`、`resources/**`）。

## 二、修改文件说明

### 新增插件实现（`examples/petcore-mods/fun.travel/`）

| 文件 | 规模 | 改动意图 |
|---|---|---|
| `examples/petcore-mods/fun.travel/mod.json` | 23 行 | 声明 `fun.travel` v2.0.0 标准 feature 清单与 7 项所需能力。 |
| `examples/petcore-mods/fun.travel/host/__init__.py` | 3 行 | 导出 `create_host` 入口。 |
| `examples/petcore-mods/fun.travel/host/factory.py` | 47 行 | 注册右键菜单 `旅行手账`（`open`）与设置页 `旅行青蛙`（`travel`）贡献。 |
| `examples/petcore-mods/fun.travel/host/catalog.py` | 375 行 | 零 Qt/零网络只读词库加载器：解析 16 种行囊道具（含定向车票/消耗品）、30 目的地、7 槽位 18 件家具、10 位访客画像与 12 项称号，带随包路径防逃逸检查。 |
| `examples/petcore-mods/fun.travel/host/home_engine.py` | 1120 行 | 零 Qt/零网络小屋纯逻辑引擎：实图校准的 7 点位与 20 株花槽坐标、三叶草惰性生长/四叶草变异、杂货铺与消耗品库存、5 券/8 抽保底福引摇奖、桌边留粮、AI 娘访客招待与好感回礼、12 项称号与 `RoomPetAgent` 屋内行为状态机。 |
| `examples/petcore-mods/fun.travel/host/engine.py` | 509 行 | 零 Qt 出行纯逻辑：定向车票锁类、金四叶草/蛋包饭/大闸蟹与称号加成权重、归来三叶草/抽奖券结算、反重复来信轮转、4 类 LLM Prompt 守卫与全维度收集统计。 |
| `examples/petcore-mods/fun.travel/host/store.py` | 356 行 | 零 Qt 原子 JSON 存储（临时文件 + `os.replace`）、坏文件 `.corrupt` 自愈、v1.1→v2.0 状态与特产柜一次性无损迁移、非收藏明信片 60 张滚动保留与封面安全拷贝。 |
| `examples/petcore-mods/fun.travel/host/llm.py` | 134 行 | 仅经 `HostPorts.api.stream_chat` 与 `petcore.storage.personas` 异步现写明信片，异常/超时静默回退离线库。 |
| `examples/petcore-mods/fun.travel/host/runtime.py` | 1151 行 | 零顶层 Qt 运行时：多宠出行与重启恢复、消耗品校验扣减、归来奖励与记忆/语音联动、桌边留粮自动出行、小屋全部原子交互动作、`ResourcesPort.bundle_path` 角色帧序列解析与 60s 低频稳态巡检。 |
| `examples/petcore-mods/fun.travel/host/frameseq_player.py` | 185 行 | 路径级懒索引 `shenshen` 真实透明帧序列（31 套动画）+ 96 帧 LRU 缩放缓存 + 透明紧裁贴地 + 缺失优雅回退。 |
| `examples/petcore-mods/fun.travel/host/room_canvas.py` | 824 行 | 交互式手绘小屋画布（15fps 仅在小屋页可见时运转）：日夜底图、原木/鎏金明信片相框、7 槽位家具、餐桌留粮徽标、20 株点击/拖扫收割三叶草与飘字粒子、透明访客呼吸动画与轻提示徽标、深度排序动画肥鱼与防遮挡明暗气泡。 |
| `examples/petcore-mods/fun.travel/host/panel.py` | 2995 行 | 非模态五页手账弹窗（`TravelJournalDialog`：`小屋`/`出发`/`杂货`/`明信片`/`图鉴`），内置布置抽屉、访客招待卡、挂画选择、桌边留粮、复古摇奖机、称号簿、特产柜与 Qt6 动态 `QScrollArea` 高度同步。 |
| `examples/petcore-mods/fun.travel/host/settings_page.py` | 366 行 | 扩展管理内嵌设置页（`TravelSettingsPage`）：动态资源/家具/称号/奇遇收集进度、9 项偏好与完整 `dirty()` / `confirm_save()` / `discard_changes()` / `keywords()` 契约。 |
| `examples/petcore-mods/fun.travel/resources/data/travel_catalog.json` | 1961 行 | `schema: 2`：16 种行囊道具、30 目的地（90 离线明信片 + 51 回访台词）、18 件家具玩具、10 位访客喜好与台词、12 项旅途称号。 |
| `examples/petcore-mods/fun.travel/resources/images/**/*.webp` | 58 个文件（2,737.5 KB） | 原有 30 张 `768×432` 明信片插画（2,137.7 KB）+ v2.0 新增 28 张小屋素材（599.8 KB：日夜小屋底图 2 张 `960×600` + 16 件透明 RGBA 家具玩具 + 10 位透明 RGBA 坐垫团子 AI 娘访客）。 |

### 打包、脚本、文档与测试接线

| 文件 | 改动意图 |
|---|---|
| `packaging/petcore.iss` | 新增默认不勾选的 `mod_travel` 可选安装任务及 `{app}\mods\fun.travel` + `.trusted` 拷贝项。 |
| `scripts/install_example_mods.ps1` | `$ids` 列表追加 `fun.travel`（本机未执行，谨守不写入 C 盘约定）。 |
| `examples/petcore-mods/README.md` | 示例包总数由 12 更新为 13 并更新 `fun.travel` 2.0.0 说明与安装命令。 |
| `tests/test_petcore_example_mods.py` | 将 `fun.travel` 纳入官方示例清单校验、FeatureManager 加载与干净根目录安装门禁。 |
| `tests/test_petcore_travel_mod.py`（925 行） | 14 组全覆盖测试：30 目的地 + 58 张 WebP（含 26 张透明精灵四角 alpha=0 断言）、三叶草再生/四叶草变异、商店与 5 券/8 抽保底福引、桌边留粮自动出行与定向车票、访客特产投喂回礼、v1.1→v2.0 无损迁移、`RoomPetAgent` 状态机、五页明暗/440px 零横向溢出与画布定时器启停生命周期。 |

### 未改动

- `petcore/` 全部 Core 模块（含 `config.py`、`settings_schema.py`、`ui/app.py`、`ui/pet_window.py`）：完全未改动。
- 用户本机 C 盘 `%APPDATA%\dsh-pet-core\mods`：严格未写入任何文件。

## 三、实现要点

1. **零 Core 侵入复用 31 套 `shenshen` 真实帧动画**：通过公开只读端口 `HostPorts.resources.bundle_path("assets", "characters", char_id, "frameseq")` 路径级懒索引动画目录，配合 96 帧 LRU 缩放缓存与透明内容紧裁贴地，无需把主宠帧素材重复打进扩展包，也不改 Core 代码。
2. **外边界 + 内封闭绿幕/品红幕 BFS 透明抠图**：初轮资产质检暴露单纯外边界 flood-fill 会在发丝/呆毛/发条钥匙内环残留绿点；升级为外边界 + 内部纯色度孔洞双重 BFS + 2px 去溢色后，白色系角色（GPT 娘、Doro、别人家的小肥鱼、GLM、千问、MiniMax）与绿叶盆栽（品红幕）均实现零穿孔、零绿边 **28/28 PASS**。
3. **Qt6 动态 `QScrollArea` 纵向挤压与气泡防遮挡修复（实机截图先抓出）**：
   - 原生 Windows 首轮截屏发现动态新建卡片在未 polish 前 `sizeHint()` 偏小，导致杂货/明信片/图鉴三页不出现纵向滚动条而把卡片压扁；新增 `_apply_scroll_heights()` + `QTimer.singleShot(0)` 异步复算 `heightForWidth(vw)` 后，10 张实机截图全量恢复平滑纵向滚动条且 `visible_content_hbar_max == 0`。
   - 画布同屏最多显示 1 条小肥鱼气泡（布置模式隐藏气泡），访客完整台词直接展示于舞台下方「小屋访客」卡，画布上仅在访客头顶左上展示紧凑 `💬`/`💕` 徽标，彻底消除对 20 株三叶草、餐桌便当、外出留字牌、小肥鱼与 440px 访客名牌的遮挡。

## 四、性能分析

**方法（可复现）**：`$env:PYTHONPATH='e:\Work\dsh-pet-0'; .venv\Scripts\python.exe C:\Users\26102\.gemini\antigravity\brain\d1064ad4-de1f-4c19-8728-815371bae7b5\scratch\verify_travel_v2_native.py`
**环境**：Windows 11 x64 / Python 3.12.10 / PySide6 6.12.0（原生 `platformName="windows"`，非 offscreen）

| 指标 | 实测值（v2.0.0） | 样本量 | 归属 |
|---|---:|---:|---|
| 词库冷加载 `load_catalog()`（schema 2） | **1.348 ms** | 1 次冷启（后续 `@lru_cache` 命中） | 新增启动路径 |
| 小屋舞台单帧完整绘制 `TravelRoomCanvas.grab()`（含 31 套帧索引 + 7 槽家具 + 20 株草 + 访客） | **3.672 ms** | 40 帧均值（15fps 预算 66.7 ms，占 5.5%） | 仅小屋页可见时运行 |
| 三叶草花圃惰性生长结算 `sync_clover_patch()` | **4.54 µs** | 200 次均值 | 打开小屋 / 60s 巡检 |
| 屋内肥鱼自主行为单步 `RoomPetAgent.step()` | **0.54 µs** | 1000 步均值 | 仅小屋页 15fps 帧内 |
| 福引摇奖机抽奖 `spin_lottery()` | **1.75 µs** | 200 次均值 | 用户点击摇奖时 |
| 整包严格白名单 ZIP 体积（含 58 张 WebP + 源码 + 词库） | **2,928,912 B（2.79 MiB，72 文件）** | 1 次构建 | 远低于市场 64 MiB 上限 |

**结论**：
1. **稳态开销**：未打开旅行手账或切离「小屋」页签时，`TravelRoomCanvas` 15fps `QTimer` 立即停转（测试显式断言 `is_timer_running() is False`），后台仅保留 1 条 60s 周期巡检定时器，对主进程零持续绘制开销。
2. **新增路径成本**：打开小屋单帧绘制 3.67 ms（仅占 15fps 周期的 5.5%）；收草、买家具、摇奖、招待访客均为微秒级纯计算 + 单次原子写盘。
3. **系统调用/网络/线程**：小屋大厅、收草、杂货、摇奖、访客招待均 100% 离线零网络、零新增常驻线程；仅 LLM 现写明信片沿用受控单次 daemon 线程。
4. **内存与磁盘**：帧序列解码带 `MAX_CACHED_PIXMAPS = 96` 缩略图 LRU 上限（< 6 MB），关窗 `shutdown()` 立刻清空全部 `QPixmap` 缓存；全包 58 张 WebP 仅 2.67 MiB。

## 五、实机运行记录

1. **原生 Windows Qt 实机运行与 10 张全场景视觉验收（v2.0.0）**：
   - 命令：`$env:PYTHONPATH='e:\Work\dsh-pet-0'; .venv\Scripts\python.exe ...\scratch\verify_travel_v2_native.py`
   - 真实输出：`platformName="windows"`，`shenshen_clips_indexed=31`，`visible_content_hbar_max=0`，`C_DRIVE_MOD_EXISTS=false`，全部 10 张截屏（日间小屋+访客、布置抽屉、夜间外出态、出发+桌边留粮、杂货+福引中奖、明信片+挂墙按钮、图鉴称号簿、图鉴特产柜、深色小屋、440px 窄窗小屋）均具正常纵向滚动条（`vbars: 118–1361`），经只读视觉审查代理 3 轮严审最终 **10 / 10 PASS**。
2. **58 张随包 WebP 美术独立视觉抽检**：
   - 原有 30 张明信片插画（v1.1/L215）**30 / 30 PASS** + 新增 28 张小屋/家具/透明坐垫团子 AI 娘访客（v2.0/L216）**28 / 28 PASS**，合计 **58 / 58 PASS**。
3. **边界与失败路径确认**：
   - 旧版 v1.1 `state.json`（无 `home` 字段）加载时一次性回填特产柜与行程统计且再完成 1 次旅行不重复计数；
   - 缺货消耗品（定向车票/特供便当）出发被拦截且按钮清晰置灰；8 抽内必定触发金球限定家具保底；投喂访客只减 `pantry` 不删永久 `souvenirs` 图鉴；
   - 损坏 `state.json` 自动 `.corrupt` 备份自愈；路径逃逸封面与免打扰回访均正确拦截。
4. **未自动验证边界（诚实声明）**：
   - 未连接真实付费外部 LLM API Key 发公网请求（LLM 分支通过 mock `ApiPort.stream_chat` 验证线程/超时/回退完整闭环）；
   - 未在本机执行 Inno Setup 全量打包覆盖安装，且按用户要求未向本机 C 盘 `%APPDATA%\dsh-pet-core\mods` 写入；
   - 未在 macOS/Linux 真机验证原生 GUI 渲染。

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `.venv\Scripts\ruff.exe check examples/petcore-mods/fun.travel tests/test_petcore_travel_mod.py tests/test_petcore_example_mods.py` | **All checks passed!** |
| 架构 + 安装器 + 示例 + 插件 + 文档 + 报告纪律 | `.venv\Scripts\python.exe -m pytest -q tests/test_petcore_architecture.py tests/test_petcore_installer_mods_opt_in.py tests/test_petcore_example_mods.py tests/test_petcore_travel_mod.py tests/test_petcore_docs.py tests/test_pr_report_discipline.py` | **457 passed** |
| 受影响测试族 3× 并发压测 | 3 路并发 `.venv\Scripts\python.exe -m pytest -q tests/test_petcore_travel_mod.py` | **3/3 PASS**（各 14 passed） |
| 扩展严格白名单 ZIP 构建 | `.venv\Scripts\python.exe scripts/build_petcore_extensions.py --packs fun.travel --strict --output <scratch>/ext_build_v20 --force` | **PASS**（72 files, 2.79 MiB, `blocked=0 unknown=0`） |
| 原生 Windows 实机截图与基准 | `$env:PYTHONPATH='e:\Work\dsh-pet-0'; .venv\Scripts\python.exe ...\scratch\verify_travel_v2_native.py` | **PASS**（`platformName="windows"`, `shenshen_clips_indexed=31`, `room_paint_ms=3.672`, `hbar=0`, `C_DRIVE_MOD_EXISTS=false`, 10/10 视觉 QA PASS） |

---

## 七、v2.1.0 增补交付（22 张透明食物素材 + `MerZlin/dsh-pet-mod` 改名迁移 + 独立 EXE & APK）

- **22 张手绘透明食物素材接入（`resources/images/foods/*.webp`，`132.3 KB`）**：
  - 全部 22 张原图裁边压缩至 `<=200px` RGBA WebP 且四角严格 `alpha=0`；
  - 餐桌美食家具扩至 **37 件**（升级大闸蟹/冰淇淋/蓝鲸 Token 币，新增月饼/零食/红烧肉/番茄炒蛋/白饭/油条/白粥/蓝鲸碗汤圆/蓝鲸碗水饺/粽子/糖葫芦/草莓蛋糕/西瓜/青团/年糕/腊八粥/重阳糕/长寿面/阳春面，补齐 `中秋赏月吃月饼`、`偷吃零食被抓住` 等动画绑定）；
  - 行囊扩至 **18 款零食便当 + 8 护身符**，杂货铺与出发页显示真实食物缩略图，小屋木桌左侧直接渲染所选「桌边留粮」实物贴图，440px 窄窗全 5 页实测 `MAX_HBAR_440 = 0`。
- **独立双端与 `MerZlin/dsh-pet-mod` 仓库迁移**：
  - `gh repo rename` 将 `MerZlin/Animations` 改名为 `MerZlin/dsh-pet-mod`（原 `packs/`、`packs-index.json`、`dlc-index.json`、`packs-v1` 完整保留），同步更新主仓 `external_links.py` 等引用，7 组 **479 passed**；
  - Windows 独立版 `TravelFeiyu.exe`（`TravelFeiyu-windows-x64-v2.1.0.zip`，`70.54 MiB`，内置 29 段轻量化动画 `18.84 MB`）真机 `--smoke-check` 退出码 `0`（截图 `528 KB`）；
  - 移动端 Web + Capacitor APK 工程（`travel-feiyu/mobile/`，内置 20 张 WebP 精灵表 `3.01 MB`）本机 `tsc --noEmit` + `vite build`（`348ms`）+ `node --test`（`2/2 PASS`），由 `MerZlin/dsh-pet-mod` GitHub Actions 云端自动构建 `TravelFeiyu-android-v2.1.0.apk`；
  - 严格白名单 mod 包 `fun.travel-2.1.0.zip`（`94 files, 2.93 MiB, blocked=0 unknown=0`）。
