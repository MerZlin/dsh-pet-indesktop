# 设置变更准入与准出标准

本文件是 Settings System 的变更门禁。适用于新增、移动、重命名、删除或改变任何持久设置，以及修改设置页布局、保存语义、平台可见性和依赖关系。

## 准入：什么时候值得进入设置页

候选项必须同时满足：

1. **它是偏好**：表达用户希望应用以后持续采用的行为，而不是一次性命令、当前状态或诊断信息。
2. **低频且跨任务**：用户无需在主要交互过程中频繁切换；高频命令应留在右键菜单或任务现场。
3. **有可靠默认值**：未配置时产品仍能安全、可预测地工作；默认值适合多数用户。
4. **归属唯一**：能归入一个稳定 `domain_id/group_id`；其他入口只提供搜索别名或深链，不复制开关。
5. **值得让用户决策**：产品无法可靠自动推断，操作系统也没有更合适的全局控制。
6. **契约完整**：已定义支持能力、平台差异、依赖项、保存时机、迁移和恢复策略。

以下内容默认不准入：

- “播放一次”“立即隐藏”“检查更新”等命令；
- 可由应用稳定推断的实现参数；
- 仅用于暴露内部调试状态的开关；
- 操作系统已经统一管理的 DPI、系统字体或全局辅助功能；
- 没有稳定默认值、迁移方式或失败恢复路径的实验参数。

确需暴露的专家参数进入一层 `advanced` 披露，并提供风险/效果说明。实验功能必须有明确生命周期、默认关闭、兼容策略和移除条件。

## 准入记录

每个设置在注册表中至少声明：

```text
setting_id
domain_id / group_id
title / description / search_aliases
default
capability_requirement / platform_availability
disclosure_level             # primary | advanced
dependency
preview_target
commit_policy                # immediate | on_finish | confirm
migration
recovery
```

新增一级能力域还需证明：它代表长期独立用户目标，预计包含至少两个稳定设置组，且放入现有域会显著降低可发现性。平台名称、代码模块和短期功能品牌不能单独构成能力域。

## 准出：修改设置页何时可交付

### 1. 契约

- 归属、文案、默认值、依赖、能力条件、披露层级和保存语义均已评审。
- 配置向前/向后迁移可解释；旧 key、旧入口和搜索别名有明确去向。
- 失败时有默认值、回滚或安全入口，不会让用户无法重新打开设置或退出应用。

### 2. TDD

- 每个行为切片先出现能因缺少该行为而失败的 focused test，再以最小实现转绿。
- 纯规则从公开领域 seam 测试；Qt 行为从设置窗口或实际菜单 seam 测试，不断言私有调用顺序。
- 至少覆盖默认值、持久化 round trip、迁移、依赖、平台 capability matrix、搜索/深链、保存策略和恢复路径。
- 相关测试与全量 `python -m pytest -q` 通过；`git diff --check` 通过。

### 3. 布局与可访问性

- `compact / standard / wide` 内容宽度下无裁切、遮挡、不可达控件或错误滚动。
- 系统字体、放大字体、中英文长文案和 High DPI 下布局按字体度量增高或换行。
- Tab 顺序、键盘操作、可见焦点、accessible name/description 和焦点恢复可用。
- 明暗主题的文字、边界、禁用态、hover/pressed/focus 状态可辨认。
- 动效有明确用途、可中断并尊重系统 reduced-motion 能力；设置表单不使用破坏阅读顺序的瀑布流。

### 4. 跨平台

- macOS、Windows、Linux 共享 setting ID、默认值、依赖和保存语义。
- 永久不支持的能力不创建控件；暂不可用的能力保留并解释原因。
- capability fake 覆盖三端组合；至少在当前可用平台完成真实 GUI 验收。
- 交付说明区分“真实平台已验证”和“模型/CI 已覆盖”，不推断未执行的平台结果。

### 5. 视觉与文档

- 受影响页面和菜单有代表性截图：默认、长文本、窄宽度、平台条件和错误/禁用态。
- 实时预览与最终呈现使用同一模型，不维护演示专用副本。
- 改变 Shared UX Contract、Settings System 或 Menu Action Model 时更新 `CONTEXT.md`；只有长期且非显然的工程约束才进入 agent 文档。

满足以上全部适用条目才可交付；不适用项需在变更记录中说明原因。

## 变更记录

### 2026-12-14 — 新增「拖动时不中断当前动画」(`drag_keep_animation`) 与「桌宠靠近自动互聊」(`pet_social_enabled`)

| 项 | 本刀口径 |
|---|---|
| setting_id / 键 | 1) `drag_keep_animation`（按宠独立布尔键，默认 `False`，`DEFAULTS` + `settings_schema.py` + `InteractionPage`「拖拽与弹弓」分页）；2) `pet_social_enabled`（全局布尔键，默认 `True`，`DEFAULTS` + `GLOBAL_CONFIG_KEYS` + `PetManager.SHARED_KEYS` + `settings_schema.py` + `PetsPage`「互动与神秘仪式」卡片）。另在 `PetsPage` 同步提供「聚众神秘仪式」命令入口（与右键 `mysterious_ritual` 子菜单经 `coverage.py` 对齐）及「预制聊天词库」AI 批量生成扩充按钮（写入 `<data_root>/pet-social-scripts.json`，不新增配置键）。 |
| domain_id / group_id | `drag_keep_animation` → `interaction / drag`；`pet_social_enabled` → `pets / social`（均唯一归属、无重复开关） |
| 平台可用性与能力条件 | Windows / macOS / Linux 三端共用同一 schema、默认值与保存语义；无平台专属隐藏 |
| 保存与即时生效 | 遵循设置窗「保存/取消」草稿语义（修复了 `PetsPage.dirty()` 原先用实时配置自比导致未标脏的既有缺陷）；保存后 `drag_keep_animation` 下一次拖拽立即生效，`pet_social_enabled` 立即同步到全部子宠并由 `PetSocialCoordinator` 启停（关闭时立即中止进行中的互聊） |
| 迁移与恢复 | 缺省安全回退默认值（`False` / `True`），非布尔脏值回退默认；用户自定义互聊词库可点击「恢复内置词库」清空自定义覆盖，随包只读 175 组词库永不被改写 |
| 验证证据 | 新增 `test_petcore_drag_keep_animation.py`、`test_petcore_social_and_ritual.py`、`test_petcore_collision_main_parity.py`；覆盖 `test_petcore_settings_cli.py`、`test_petcore_settings_coverage.py`、`test_petcore_menu_cli.py`、`test_petcore_menu_layout.py`；Windows 原生字体 1100×760（浅/深）+ 720×500（窄窗）6/6 截图视觉验收 PASS 且 `visible_content_hbar_max == 0`。macOS/Linux 真机 GUI 未在本机实测。详见 `docs/PR-REPORT-PETCORE-DRAG-SOCIAL-RITUAL-COLLISION-2026-12-14.md`。 |

### 2026-12-09 — 「使用手册 → 给 AI 的提示词」新增小白自制 Mod 前置提示词生成器（不新增配置键）

| 项 | 本刀口径 |
|---|---|
| setting_id / 键 | **不新增任何持久化设置键**（`DEFAULTS`、`GLOBAL_CONFIG_KEYS` 与 `settings_schema.py` 均零变动）；属于只读/草稿式提示词生成视图 |
| 归属 | 「使用手册 → 给 AI 的提示词」页内新增「让 AI 帮你做 Mod（小白前置提示词）」卡片（位于「设置助手提示词」上方，保留原 3 个子页 `faq`/`wiki`/`ai` 不变）；「扩展管理 → 功能扩展」卡片追加「自己做 Mod → 获取 AI 制作提示词」深链入口 |
| 为什么准入 | 面向零基础用户降低自制桌宠 Mod 门槛：按 6 类真实受支持的 Mod 类型（通用选型 / 轻量互动与定时 / 对话窗内嵌 `chat_view` / 独立弹窗小游戏 / AI·语音·屏幕联动 / 纯素材角色包）自动注入本机真实路径与 petcore 0.5.0 硬规范，并允许小白用大白话填写功能需求实时拼入提示词后一键复制或导出 `.md` |
| 保存与回滚 | 无持久化状态：切换 Mod 类型、输入草稿需求、复制剪贴板或导出 `<data_root>/mod-ai-prompt-<type>.md` 均保持 `ManualPage.dirty() == False`，取消设置窗无副作用 |
| 版式与可达性 | 随包静态模板 `petcore/ui/settings/mod_ai_prompts.py`（零 Qt/零网络，使用 `str.replace` 防花括号异常）；为 `#manualAiPrompt` / `#manualModAiPrompt` / `#manualModRequirement` 补充内边距与蓝框焦点样式；`ModsPage` 新增行使用 `expand=True`；明暗 `1100×760` 与窄窗 `720×500` 原生字体截图验收均 `hbar_max == 0`、无裁切 |
| 搜索 | 注册 `MOD_AI_PROMPT_KEYWORDS`（`做 Mod`、`自制 Mod`、`前置提示词`、`小白`、`番茄钟`、`chat_view`、`小游戏`、`角色包` 等），搜索或深链 `manual#做 Mod` 自动切换至「给 AI 的提示词」分页并滚动定位 |

### 2026-12-03 — DLC 安装位置选择、进度网速与 aboutme 一条龙（dlc_install_dir）

| 项 | 本刀口径 |
|---|---|
| setting_id / 键 | 新增全局路径键 `dlc_install_dir`（`DEFAULTS=""`、`GLOBAL_CONFIG_KEYS`、`_normalize`、`_LABELS["dlc_install_dir"] = "DLC 默认安装目录"`）；留空按类型默认写入 `<data_root>/mods`、`dlc`、`dlc/llm-runtime` |
| 归属 | 「资源与 DLC」目录卡片新增「DLC 默认安装目录」行（更改目录 / 打开 / 恢复默认）；所有 DLC 与 `aboutme` 下载前弹出位置选择框 `DlcInstallLocationDialog`，并带「将此目录设为默认安装位置」勾选 |
| 为什么准入 | 用户需要自主决定 DLC/扩展/独立工具落盘磁盘路径，并在下载时记住偏好；`local_llm_models_dir` 继续独立归属本地模型目录 |
| 保存与回滚 | 设置页行通过常规提交链写入；弹窗内勾选「设为默认」通过 `SettingsDialog.commit_external_key` 立即落盘并推进基线（取消设置窗不会意外回滚已落盘 DLC 目标）；加载器仅扫描 `dlc-state.json` 登记的自定义目录，功能扩展在自定义目录内禁用 `.trusted` 自动放行 |
| 版式与可达性 | 进度条改用千分比 `_BAR_SCALE = 1000` 避开 `QProgressBar` >2 GiB 32 位溢出，`DownloadPanel` 设 `Expanding/Minimum` + `updateGeometry()` 修复 `720×520` 下按钮裁切；明暗双色 `location_dialog` 与三入口（DLC 页/扩展页/多宠页）全量截图 `hbar_max == 0` |
| 搜索 | 注册 `("DLC 默认安装目录", "安装位置", "安装目录", "路径")` 与 `("aboutme", "GPT 动作包", "角色包", "动作包", "一键下载")`，设置搜索可直达对应行 |

### 2026-11-21 — API 页「本地模型指南」只读子页（不新增配置键）

| 项 | 本刀口径 |
|---|---|
| setting_id / 键 | **不新增任何持久化设置键**（`DEFAULTS`、`GLOBAL_CONFIG_KEYS` 与 `settings_schema.py` 均零变动）；属于向导与可复制指南视图 |
| 归属 | 「API 与账户」拆分两个页内分页：`服务配置`（原有表单）与 `本地模型指南`（只读 `QPlainTextEdit#apiLocalGuidePrompt` +「复制指南给 AI」按钮） |
| 为什么准入 | 本地部署（GGUF / llama.cpp / Ollama / LM Studio / vLLM 与 GPT-SoVITS / OpenAI 兼容 TTS）需要先启动本机 HTTP 服务再回桌宠填写多项跨页设置；提供真实路径注入 + 一键复制给 AI 可降低手工错填概率，同时不污染设置键表 |
| 保存与回滚 | 本子页无表单状态：点击「复制指南给 AI」只写系统剪贴板并更新行内提示，`page.dirty()` 保持不变，取消设置窗无副作用 |
| 版式与可达性 | 随包静态文案 `petcore/ui/settings/local_model_guide.py`（不读 `docs/`）；切换分页动态调整 `SettingsTabContainer.stack` 宽度策略——`服务配置` 维持 `MinimumExpanding`（720×500 下保留横向滚动条，「保存服务」可达），`本地模型指南` 切 `Ignored`（720×500 零横向滚动、`hbar_max == 0`）；补充焦点蓝框样式、`accessibleName/Description` 与明暗双色截图 |
| 搜索 | 注册 `LOCAL_MODEL_GUIDE_KEYWORDS`（`本地模型`、`本地部署`、`GGUF`、`llama.cpp`、`Ollama`、`LM Studio`、`vLLM`、`GPT-SoVITS`、`api_v2`、`本地语音` 等）到控件与 `ApiSettingsPage.keywords()`，搜词自动切换并定位到 `local_guide` 分页 |
| 测试 | `tests/test_petcore_api_local_guide.py`、`tests/test_petcore_api.py`、`tests/test_petcore_api_presets.py`、`tests/test_petcore_manual_page.py`、`tests/test_petcore_settings.py`、`tests/test_petcore_settings_coverage.py` |
| 未验证 | macOS 与 Linux 真机字体下该子页渲染未测（仅验证 Windows 原生 Qt 字体 1100×760 明/暗与 720×500 窄窗）；真实设置页改动未影响后端配置读写 |

### 2026-11-20 — GitHub 公益加速镜像与自定义前缀（`pack_mirror_policy` 扩展 + `pack_mirror_custom_url`）

| 项 | 本刀口径 |
|---|---|
| setting_id / 键 | 扩展全局 `pack_mirror_policy`（默认 `"auto"`，新增 `gh-proxy`/`ghfast`/`ghproxy-net`/`ghproxy-cc`/`ghproxy-auto`/`custom`）；新增全局 `pack_mirror_custom_url`（str，默认 `""`，≤512，只接收无凭据/无 query/fragment 的 `https://` 根前缀，规范化补尾 `/`） |
| 归属 | 「常规 → 数据 → 下载镜像」与紧邻其下的「自定义镜像前缀」 |
| 为什么准入 | 不同地区与代理环境下官方 GitHub 与各公益反代的连通性/速率差异极大，且自建/新公益站无法靠应用自动推断；默认 `auto` 保持既有行为逐字节不变 |
| 明确不加键 | 轮询超时、单节点健康分、是否跳过清单等不暴露（清单/索引硬编码永不走第三方反代） |
| 作用域 | 两键均在 `GLOBAL_CONFIG_KEYS`，由 `ScopedConfig` 全局读写，对素材包、aboutme 角色包、Core 更新包、市场包体与树目录安装生效 |
| 保存与回滚 | 下拉切换与前缀输入均实时归一化写入并触发 `changed`（无效输入在配置里落空串并展示行内提示，不打断输入）；`dirty()` 纳入两键变化，`confirm_save()` 刷回规范格式并推进基线，`discard_changes()` 全量回滚 |
| migration / recovery | 旧配置无 `pack_mirror_custom_url` → `_normalize` 补 `""`；未知 `pack_mirror_policy` 回落 `"auto"`；公益镜像失败/被拒/摘要不符自动清 `.part` 并回退到原有官方 GitHub / jsDelivr 分片 |
| 版式与可达性 | 「下载镜像」改 `expand=True`（720 px 下拉框最小宽降至 416 px 安全区内）；「自定义镜像前缀」仅选中 `custom` 时可编辑，切换其它选项时置灰但保留已填文本；`#customMirrorPrefix` 接入 `style.py` 的 32 px 焦点与禁用态 token |
| 搜索 | `search_keys` 与 `GeneralPage.keywords()` 补入 `gh-proxy`/`ghfast`/`ghproxy`/`公益镜像`/`自定义镜像`/`镜像前缀`；`settings_schema.py` 枚举同步为 `ALL_MIRROR_POLICIES` |
| 测试 | `test_petcore_github_mirrors.py`、`test_petcore_config_scope.py`、`test_petcore_settings_cli.py`、`test_petcore_pack_download.py`、`test_petcore_settings_assets_links.py`、`test_petcore_sprite_pack.py`、`test_petcore_update.py`、`test_petcore_market_install.py`、`test_petcore_url_install.py` |
| 未验证 | 126 MiB 完整素材包经公益站全量端到端耗时、macOS/Linux 真机设置页（本机 Windows 已做 offscreen+原生字体截图与真机网络探针） |

### 2026-11-15 — GPT-SoVITS 本地语音（4 个新键）

| 项 | 本刀口径 |
|---|---|
| setting_id / 键 | `speech_local_ref_audio`（≤512，默认空）、`speech_local_prompt_text`（≤500，默认空）、`speech_local_prompt_lang`（默认 `zh`）、`speech_local_text_lang`（默认 `zh`） |
| 归属 | 设置 →「语音」→「自定义 / 本地部署 TTS（HTTP）」；协议选「GPT-SoVITS（api_v2 POST /tts）」时可编辑，其它协议置灰但保留值 |
| 为什么准入 | 参考音频（音色）与它的文本只有用户知道，无法由应用推断；默认空 = 现有 openai/simple 协议行为不变 |
| 明确不加键 | 采样步数、切分方法（固定 `cut5`）、`media_type`（固定 wav）、`streaming_mode`（固定 false）都是实现参数 |
| 作用域 | 4 个键都是全局键（与既有 `speech_local_*` 一致）；`GLOBAL_CONFIG_KEYS` 与 `settings_schema.py` 已登记 |
| 保存语义 | 走既有差异写回（`CONFIG_KEYS` → `_on_changed`）；保存/取消/快照回滚由 `VoicePage` 统一处理，切协议不丢值 |
| migration / recovery | 旧配置无键 → `_normalize` 补默认；语言码只做字符集/长度清洗，服务端按自身版本拒绝并给出可见错误；缺参考音频时 provider 报「未配置」并回退 |
| 语义 | `gpt_sovits` 发 `POST /tts`（text/text_lang/ref_audio_path/prompt_text/prompt_lang/text_split_method/speed_factor/media_type/streaming_mode），产物固定 wav；缓存键含参考音频/参考文本/两种语言；请求仍 `direct_only=True` |
| 版式与可达性 | 参考音频 = 路径框 +「选择文件…」；参考文本单行；语言是「参考 / 合成」两个下拉同一行；非该协议整行置灰 |
| 搜索 | 行标题/提示自动进索引；页面 `keywords()` 已含「本地」「语音」 |
| 测试 | `test_petcore_speech_local.py`（请求体/缺参考音频/wav 后缀/缓存键/归一化/全局键）、`test_petcore_settings_voice.py`（行启用/写键/取消回滚）、`test_petcore_settings_cli.py`（schema 集合） |
| 未验证 | 真实 GPT-SoVITS api_v2 联调（缺 GPT/BERT/HuBERT/参考音频）；真实音色与 CPU 实时率 |

### 2026-11-03 — AI 表情包回复（`ai_meme_reply_enabled`）+ 提示词上限可见

| 项 | 本刀口径 |
|---|---|
| setting_id / 键 | `ai_meme_reply_enabled`（bool，默认 False）；`MAX_AI_SYSTEM_PROMPT=20000` 是代码常量（不是键） |
| 归属 | 扩展管理 → AI 对话 →「对话动作」卡，「朗读回复」之后 |
| 为什么准入 | 是否让桌宠用表情包接梗只有用户知道；默认关 = 不改变存量行为；提示词上限是既有 20000 契约的可见化，不新增键 |
| 明确不加键 | 目录、清单上限（60）、贴纸边长（240/160）、GIF 起播策略都是实现参数，不暴露 |
| 作用域 | `ai_meme_reply_enabled` 是全局键（与既有 `ai_*` 一致），所有宠共用同一份设置与彩蛋目录 |
| migration / recovery | 新键：旧配置无它 → `_normalize` 补 False；无迁移、无删除路径；提示词超限由设置页当场截断，`Config` 仍兜底截断并 warning |
| 语义 | 开启后主对话/快速对话追加清单，模型写 `[表情: …]`；runtime 只在清单内匹配并改成 Markdown 图片；历史消息剥掉图片语法；OCR/翻译/截图问答不受影响 |
| 版式与可达性 | 新增 1 行勾选 + 说明（含当前目录与张数）；沿用 `make_checkbox`/`add_row`，窄窗可换行；提示词编辑框上方计数器不新增行 |
| 搜索 | 行文案自动进索引；`keywords()` 补「表情包/斗图/梗图/GIF」 |
| 测试 | `tests/test_petcore_meme_images.py`（目录/清单/白名单/路径穿越）、`test_petcore_ai_mod.py`（prompt/收尾/历史/设置行）、`test_petcore_chat_ui.py`（本地图/GIF/围栏/远程）、`test_petcore_quick_chat.py`、`test_petcore_api_chat_stream.py`（工具调用）、`test_petcore_ai_persona.py`（上限常量/计数） |
| 未验证 | 真机 150%/200% DPI 下的 GIF 观感与多屏；大目录（>1000 张）清单扫描耗时只做本地探针，未在低配机实测 |


### 2026-11-01 — 数据目录 / 缓存目录可配置 + 素材包应用内下载

用户需求原文：「所有缓存、存放信息的路径要求可以可选存放位置，调整后自动将对应缓存移动到
调整后的位置」「在『常规』的两个素材包下载那里，点击 Github 下载先在设置页面显示下载进度
（默认路径为桌宠所在路径开个 tmp 文件夹），然后显示实时网速」。

| 项 | 内容 |
|---|---|
| setting_id / 键 | **没有新增 `config.json` 键**。数据根/缓存根本身就是「配置文件放在哪」的答案，写进 `config.json` 会自相矛盾（搬走之后谁来读它）。改为独立的引导指针 `location.json`：常规安装 `%APPDATA%\dsh-pet-core\location.json`，绿色版 `<exe 目录>\location.json`，内容 `{"schema":1,"data_root":…,"cache_root":…}` |
| 归属 | 「常规 → 数据」卡片两行：「数据目录」「缓存目录」（路径只读框 + 更改位置… / 打开 / 清空缓存） |
| 为什么准入 | 装在哪块盘、要不要把几百 MiB 缓存从 C 盘挪走，只有用户知道；默认（不写指针）= 今天的 `%APPDATA%\dsh-pet-core`，未配置时行为逐字节不变 |
| 明确不加键 | 搬迁并发/块大小/校验方式属实现参数；`--root/--portable/--instance` 仍是 CLI 口，不进设置页 |
| 优先级 | `--root` > 指针 > 默认根；`--instance` 一律走默认根（多实例共享指针会互相抢数据） |
| 保存语义 | **命令不是偏好**：选目录 → 校验 → 复制（后台线程 + 进度/取消）→ 校验文件数与字节 → 写指针 → 提示重启。不进 `dirty()`/快照，取消设置窗不回滚（同签名面板）。指针只在**校验通过后**写，失败时旧目录不动 |
| migration / recovery | 指针缺失 = 默认根；指针损坏 → 记 warning、回落默认根、**不删不覆盖**坏文件；搬迁成功在新根写 `root-move.json`，下次启动后台删旧目录，删树前先保存并回写旧根里的指针文件（否则下次启动退化成空默认根）。日志 handler 进程内只配一次，所以改根必须重启，界面如实写「重启后生效」 |
| 缓存根范围 | 只接管 `cache/tts`、`market/downloads`、`updates/`、`packs/`；会话、记忆、feature-data、社区缓存、日志、市场索引/暂存仍在数据根 |
| 版式与可达性 | 两行都是 `expand=True`（纵向：标题/提示一行、路径框 + 按钮一行）；路径用只读 `QLineEdit`——长路径没有断点，`QLabel` 会把整页撑到 1010px 并触发横向滚动（实测过） |
| 素材包下载 | 两行素材包改为「GitHub 下载（应用内，进度条 + 实时网速 + 剩余时间 + 取消）/ 打开 GitHub / 夸克网盘」；默认落地 `<桌宠目录>/tmp`，不可写回落 `<数据目录>/tmp`；完成给「导入这个素材包」，不自动安装 |
| 测试 | `tests/test_petcore_roots.py`（29 例：指针优先级/坏指针/缓存默认/校验拒绝/复制校验/取消/任务写指针与 journal/清理保指针/设置页行）、`tests/test_petcore_settings_assets_links.py`（下载按钮不进浏览器、外链仍对、无草稿差异）、`tests/test_petcore_pack_index.py`、`tests/test_petcore_pack_download.py` |
| 未验证 | 跨盘搬迁的真实耗时与目标盘空间不足的失败路径未逐一实测（失败时旧目录不动、指针不写，有单测）；搬迁期间用户改的设置不会带去新根（文案已写「搬迁期间请不要改其它设置」） |

### 2026-10-29 — Q 弹弹性系数/次数/持续时间 + 左键穿透语义

用户需求原文：「新增可选弹性：弹性系数可调（弹的次数和持续时间），可关闭（不触发Q弹）」
「点击穿透只穿透左键……右键单点替换之前的左键单点，右键长按调出菜单，左键长按拖动」。

| 项 | 内容 |
|---|---|
| setting_id / 键 | 新增每宠 `click_squash_bounces`（int 1–5，默认 1）、`click_squash_strength`（int 30–200，默认 100）；`click_squash_enabled`/`click_squash_ms` 已存在，本次把 `click_squash_ms` 在设置页暴露 |
| 归属 | 「互动与物理 → 点击与音效 → 点击 Q 弹」行下方三行（弹跳次数/弹性强度/持续时间），关闭 Q 弹开关时三行置灰 |
| 为什么准入 | 弹性观感是用户明确想调的偏好，应用无法自动推断；默认 1 次/100%/220ms 与旧观感逐位一致，未配置时行为不变 |
| 明确不加键 | 左键转发/长按阈值（`POINTER_DRAG_HOLD_MS`/`POINTER_MENU_HOLD_MS`）是交互实现参数，先不暴露；`click_through` 仍是既有全局键，**不新增**模式键 |
| 作用域 | 两个新键是**每宠**（不进 `GLOBAL_CONFIG_KEYS`）；`click_through` 仍是全局键，托盘一次作用所有宠 |
| migration / recovery | 旧配置缺键 → `_normalize` 补默认；坏数据按 `_number` 钳制（1–5 / 30–200）并取整；`SCHEMA_VERSION` 未变。取消/`discard_changes` 回滚三行 |
| 语义与实时性 | 设置页改动即时写入当前宠配置，下一次点击/碰撞即用新参数；关闭开关后 `EffectController.start_squash` 直接 return，点击/碰撞/撞岛/落地都不弹 |
| 左键穿透 | 开关文案改为「仅左键穿透：左键单击点下层，左键长按拖动；右键单击互动、右键长按菜单」。Windows 不再整窗 `WS_EX_TRANSPARENT`；转发点击是「松手时一次 down+up」，下层拖拽/框选不支持，提权窗口收不到合成输入（如实说明） |
| 版式与可达性 | 三行沿用 `SettingsCard.add_row`，窄窗不裁切；Q 弹开关 `toggled` 同步三行 enabled |
| 搜索 | `page_interaction.keywords()` 补「弹跳次数/弹性强度/持续时间」；Q 弹/穿透行文案自动进搜索 |
| 测试 | `tests/test_petcore_interaction.py`（几何/effect/设置读取）、`tests/test_petcore_pointer.py`（状态机）、`tests/test_petcore_platform_win.py`（转发/轮询）、`tests/test_petcore_settings.py`（三行/取消回滚）、`tests/test_petcore_config_scope.py`（默认值/钳制/每宠作用域） |
| 未验证 | 真实鼠标端到端（下层按钮/右键菜单/长按拖动）需本机实机验收；非 Windows 仍是旧整窗穿透，右键不可用 |

### 2026-10-28 — 全屏自动隐藏 + 角色重命名（第二批）

用户需求原文：「在常规设置中补充一下主分支的『全屏自动隐藏』功能」「主分支可以修改动画
角色的名称，在本分支也加上」。

| 项 | 内容 |
|---|---|
| setting_id / 键 | 新增全局布尔 `auto_hide_fullscreen`（默认 **True**，同主分支 `pet/config.py:1138`）；新增全局字典 `character_aliases`（`{角色id: 显示名}`，值 ≤24 字符，空名=恢复默认） |
| 归属 | `auto_hide_fullscreen` → 「常规 → 桌宠」卡片，「开机自动启动」之后；`character_aliases` → 「常规 → 桌宠 → 角色」行的「重命名…」按钮 + 右键「切换角色」子菜单末尾的「重命名当前角色…」 |
| 为什么准入 | 两个都是**只有用户知道**的偏好：是否愿意在某些应用全屏时让桌宠消失、以及角色叫什么。应用无法推断，默认值（开/目录名）在未配置时仍可用 |
| 明确不加键 | 全屏判定参数（容差、QUNS 白名单、排除进程表）是**可由应用稳定推断的实现参数**，不设开关；重命名没有「别名列表/长度」之外的配置，24 字符上限是代码常量 `ALIAS_MAX_CHARS` |
| 作用域 | 两者都是**全局**（`GLOBAL_CONFIG_KEYS`）：进程只有一个全屏 watcher、一个角色目录，子宠设置页写的必须是同一份；`config-pet-N.json` 里不出现 |
| migration / recovery | 旧配置无键 → `_normalize` 补默认（`True` / `{}`）；坏数据（非 dict、值非字符串、含换行/控制字符、超长）逐项丢弃，不影响其它键；`SCHEMA_VERSION` 未变 |
| 语义与实时性 | 全屏开关勾掉即停表并立即恢复被自动隐藏的宠；重命名在菜单入口**立即落盘**（显式用户动作），在设置页入口跟随该页 `dirty()/confirm_save()/discard_changes()` 快照语义（取消恢复打开时的名字） |
| 版式与可达性 | 新增「全屏时自动隐藏」一行（纵向可达，720×500 下与「保存」按钮不冲突）；「角色」行由单下拉变成 `QComboBox + 重命名…` 横排（沿用 `import_row` 写法，无固定宽度）；非 Windows 上全屏行置灰并写清原因 |
| 搜索 | `page_search_texts` 自动收录新行/按钮文案；`keywords()` 补「全屏/自动隐藏/游戏/视频/fullscreen」「重命名/改名/别名」；「外观」「DIAGNOSTICS」「生成子宠」的「恰好命中 1 页」断言复跑仍绿 |
| 测试 | `tests/test_petcore_fullscreen_hide.py`（22 例：几何/状态机/配置/设置行/真 CoreHost 接线）、`tests/test_petcore_character_alias.py`（25 例：配置/显示/菜单/设置页）、`tests/test_petcore_settings.py`、`tests/test_petcore_settings_coverage.py` |
| 未验证 | 独占全屏 D3D 游戏、钉住的 UWP/永在最前的窗口、真双屏未逐一实测（几何用两块屏矩形做单测）；改名后灵动岛胶囊上的角色名仍是建岛时取的（与切角色同一条既有边界，未在本次修） |

### 2026-10-28 — API 页出厂预填 DeepSeek + 常规页两个素材包外链

用户需求原文：「API 部分，学习主分支，我们在供应商和模型之类的地方的初始值先初始设为
deepseek 官网的内容，减少小白自己填写的步骤，小白只需要填 api 就行，可以在下面放一个
deepseek api 官网，并加一个跳转默认浏览器的按钮……在『角色资源包』下方添加两个模块，
每个模块有两个直接跳转对应链接的按钮，两个模块分别是『完整角色素材包』和『高清完整角色
素材包』」。

| 项 | 内容 |
|---|---|
| setting_id / 键 | **没有新增任何持久化键**。API 页的改动只发生在「新建服务草稿」的初值（名称 / Base URL / Chat Path / 模型 / 视觉模型 / 余额协议）；两个素材包行只是外链按钮 |
| 归属 | 「API 与账户」右侧表单（新增「API 申请」行）；「常规 → 数据」卡片（`角色资源包` 之后追加两行） |
| 为什么准入 | 两条都是**命令**（打开浏览器、预填一次初值），不是偏好；按本门禁准入规则第 3 条不该新增配置键，也不该引入保存/取消语义。出厂默认值让「未保存任何服务」的首次体验只需要填 Key |
| 明确不加键 | 素材包 URL 是代码常量（`petcore/ui/external_links.py`），用户不可改、不落盘；API 预填值同样不进 `config.json`/`api.json`，用户改了才随「保存服务」写 `api.json` |
| 凭据边界 | 新增的外链按钮只 `QDesktopServices.openUrl`，本进程不发任何网络请求；API Key 仍只进钥匙串（owner `core.api`），`api.json` 里不出现 Key（新增测试断言） |
| migration / recovery | 无迁移：老用户已保存的服务按原样回显（`_populate` 走存储值）；`dirty()` 仍以「控件值 vs `_baseline`」判定，预填不会让页面一打开就是脏的；点「取消」没有新键可回滚 |
| 版式与可达性 | 新增行没有 `setFixedWidth`，按钮按文本自适应；720×500 下「保存服务」仍可达（`tests/test_petcore_settings.py:903-925` 复跑通过），窄窗沿用页面既有的横向滚动分支 |
| 搜索 | 两个素材包行的标题 / 按钮 / 提示文案自动进 `page_search_texts`；`GeneralPage.keywords()` 补 `素材包/下载/高清/网盘/github`，`ApiSettingsPage.keywords()` 补 `开放平台/API 申请`；「外观」「DIAGNOSTICS」「生成子宠」的「恰好命中 1 页」断言复跑仍绿 |
| 测试 | `tests/test_petcore_api.py`（预填默认值、只填 Key 能保存且 api.json 无 Key、开放平台按钮）、`tests/test_petcore_settings_assets_links.py`（两行位置/按钮/URL/搜索/无草稿差异）、`tests/test_petcore_settings.py`、`tests/test_petcore_settings_coverage.py`、`tests/test_petcore_pages_smoke.py` |
| 未验证 | 本机无真实 API Key，`deepseek-v4-flash` / `deepseek-v4-flash-vision-exp` 对用户账号是否有效未实测（模型行 hint 已写「如不支持可改成 deepseek-chat」的退路）；两个模块的 GitHub 按钮当前指向仓库根，换成独立素材页只改 `external_links.CHARACTER_PACKS_URL` |

### 2026-10-27 — 新增「语音」域 + 本地模型 provider + 关于页「致谢」分页/签名

用户需求原文：「把自言自语、报时等的语音生成全部加上，另外提供本地部署音频生成模型的接口
支持……在关于页设置一个致谢分页……加一个贡献者区……特别鸣谢……致谢区……感谢区（B 站
粉丝）……最后再加一个签名区」。

| 项 | 内容 |
|---|---|
| setting_id / 键 | 新增全局：`speech_local_endpoint`（str，默认 `""`，仅 http(s)、不带 `?`/`#`）、`speech_local_protocol`（`openai|simple`，默认 `openai`）、`speech_local_path`（str，默认 `""`）、`speech_local_model`（str，默认 `tts-1`）、`speech_local_voice`（str，默认 `""`）、`speech_local_format`（`mp3|wav`，默认 `mp3`）、`speech_local_timeout`（5–120 秒，默认 30）、`speech_sapi_voice`（str，默认 `""`，SAPI 独立音色，不再与 Edge 共用 `speech_voice`） |
| 新增每宠键 | `self_talk_voice_enabled`（默认 true）、`self_talk_champion_enabled`（默认 true）、`self_talk_champion_chance`（0–100，默认 8）、`click_talk_voice_enabled`（默认 true） |
| 归属 | 新侧边栏「语音」（排在「互动与物理」之后）：后端链/音色/语速/音量/缓存、本地模型、在线 Key、试听；自言自语/点击台词的语音与彩蛋开关留在各自的内嵌页 |
| 为什么准入 | 后端与音色是长期偏好、无法由应用推断；本地服务地址/协议/模型是**只有用户知道**的部署事实；彩蛋概率是用户明确想调的频率。默认值让未配置时仍按 edge→sapi 工作 |
| 明确不加键 | 贡献者/粉丝/签名都不写配置：粉丝名单是随包快照 + `<data_root>/community` 缓存，签名是固定 PNG + 同名 `signature.json`，不参与设置保存/取消回滚（点「保存签名」即生效，界面写明） |
| 凭据 | 豆包/MiMo 的 `api_key` 与本地服务的可选 `api_key` 只进系统钥匙串（owner `speech.<provider>`）；B 站 SESSDATA 只进钥匙串（owner `community.bilibili`），界面/日志/诊断快照都不回显 |
| migration / recovery | 新键全部有 `DEFAULTS` 与 `_normalize`；旧配置缺键 → 补默认（本地 provider 因 endpoint 为空自动标记「未配置」并回退）；清空 endpoint 即停用本地后端；签名/粉丝缓存删除不影响应用启动 |
| 本地路由 | 本地 TTS 一律 `prefer_direct=True` + `allowed_schemes=("http","https")`，避免系统代理把 `127.0.0.1` 带走；缓存键包含 endpoint/protocol/path/model/format，换服务不会播旧音频 |
| 测试 | `tests/test_petcore_speech_local.py`、`tests/test_petcore_settings_voice.py`、`tests/test_petcore_say_sequence.py`、`tests/test_petcore_self_talk.py`、`tests/test_petcore_community_store.py`、`tests/test_petcore_community_service.py`、`tests/test_petcore_net_credits.py`、`tests/test_petcore_about_thanks.py`；设置页标题/分页顺序同步更新 |
| 未验证 | 本地 TTS 只验证了请求形状/缓存/回退，未在本机启动真实本地服务发声。B 站粉丝快照已于 2026-10-27 用浏览器登录态抓取（3950 条记录 → 3948 个唯一用户名，`petcore/community/data/fans.json` 86KB）；它是时间点数据，之后的新粉丝要靠关于页「刷新名单」（需 SESSDATA）或重跑 `scripts/fetch_community_credits.py --fans` 更新 |

### 2026-10-26 — 新增「音乐 → 播放器标题格式（高级）」+ 扩展管理页两轴弹性

用户需求原文：「音乐识别有问题……我们重写音乐识别功能。另外还有个小改进：让设置的
「扩展管理」页的两个轴都能随设置缩放适当调整，当前的显示范围就作为下限。」

| 项 | 内容 |
|---|---|
| setting_id / 键 | `music_title_format`（str，默认 `""`，≤120 字符） |
| 归属 | 扩展管理 → 音乐 → 「识别范围」卡内的最后一行（高级披露，`expand=True`） |
| search_aliases | 行内 `QLabel` 文案已含「播放器标题格式 / 窗口标题 / foobar」，搜索直接命中 |
| 为什么准入 | **只有用户知道**自己在播放器里配了什么窗口标题格式（titleformat 是播放器侧设置），应用无法推断；默认空 = 自动（不猜顺序）仍然可用 |
| 明确不加键 | 音频会话证据、窗口标题源本身**不设开关**：属「可由应用稳定推断的实现参数」，准入规则第 2 条不准入；不可用时自动降级为只看 SMTC，代价写进设置页说明 |
| 依赖 / 平台 | 仅 Windows 的窗口标题源用得到；非 Windows 上该行照常可见（无副作用，留空即无效） |
| migration / recovery | `_LEGACY_KEY_ALIASES` 把旧壳 `foobar_title_format` 搬到本键（同名优先）；旧配置无此键 → `_normalize` 补 `""` |
| 扩展管理几何 | 导航宽 / 浏览器高 / 页面内容宽改为弹性：**字号 13 时逐像素等于现值**（190 / 260 / 420 / 860），只往上长；窗口拉大时内容跟视口、浏览器吃满高度；实现见 `petcore/ui/settings/page_extensions.py` 的 `font_scale/nav_bounds/nav_width` 与 `style.nav_row_heights` |
| 版式与可达性 | `#settingsNav` / `#extensionsNav` 的字号与行高同源（`nav_row_heights`：13→34/32、18→39/37），避免 `ui_font_size` 只放大标签而导航被 min-height 切字；720×500 下导航仍 190、Mods 页横滚不超过改前（110px） |
| 测试 | `tests/test_petcore_extensions_geometry.py`（12 例：纯函数边界、填充高度、宽轴跟窗口、字号热切换、最小窗口不回退、其它页仍 860）、`tests/test_petcore_music_mod.py`（标题格式 round-trip / 诊断视图）、`tests/test_petcore_music_lyric_quality.py`（取词打分）；`tests/test_petcore_settings.py`、`tests/test_petcore_extensions_nav.py` 全绿 |
| 未验证 | 1280/1500 宽度下的观感需用户实机确认（自动化覆盖几何断言与截图，手感未自动判定） |

### 2026-10-26 — 新增「灵动岛 → 与桌宠碰撞」键 + 「指标段」加 C 盘剩余

用户需求原文：「灵动岛和桌宠的碰撞（原主分支的颠勺和相互碰撞）加回来；给灵动岛加一个可选的
C 盘剩余空间显示选项（性能占用要低）」。

| 项 | 内容 |
|---|---|
| setting_id / 键 | `island_collision`（bool，默认 `True`） |
| 归属 | domain「外观与交互」/ group「灵动岛」，紧跟在「贴边停靠」之后（同一 `SettingsCard`，不新开页/标签） |
| search_aliases | 文案已含「碰撞 / 桌宠 / 弹开 / 顶飞」，搜索按行内 `QLabel` 命中即可 |
| 为什么准入 | 是**偏好**（用户可能不想要桌面互动），低频、有可靠默认（主分支同款默认开）、无法自动推断 |
| 依赖 / 平台 | 无平台分支；关掉后胶囊不阻挡桌宠、岛恢复 1Hz 自动让位（旧行为） |
| preview_target / commit_policy | `_on_island_changed` → `changed` → `apply_island_settings` 实时生效；标题栏 X / 确定走 `_commit()` 落盘，「取消」/Esc 恢复快照（现有语义不变） |
| migration / recovery | 旧配置无此键 → `_normalize` 补 `True`（等同主分支行为）；无迁移、无删除路径 |
| 指标段新增成员 | `island_metrics` 加合法 id `disk`（`C 盘剩余`，默认**不勾**）：「指标段」复选组第 4 位（mem 之后、gpu 之前），`_island_metrics()` 的写入顺序同步；`config.ISLAND_METRIC_IDS` 与 `island.segments.BUILTIN_SEGMENT_IDS` 两处白名单同时加（只加一处会「能勾、保存后消失」且无测试红） |
| 默认值影响 | `DEFAULTS["island_metrics"]` 保持 `["cpu","mem"]`：升级用户不会凭空多出一个段 |
| 性能说明 | 磁盘段 5 秒一拍（钳 [5,60]），单次 `shutil.disk_usage`（GetDiskFreeSpaceEx，无磁盘 IO）实测 33µs；隐藏/细条/折叠/关段即停采（无定时器、无轮询） |
| 测试 | `tests/test_petcore_disk_segment.py`（36 例：格式化/采样/闸门/配置/卡片）、`tests/test_petcore_island_collision.py`（31 例：墙/反射/拍飞/闸门/无定时器）、`tests/test_petcore_settings.py` 现有设置页用例全绿；`ruff check pet/ tests/ petcore/` 通过 |
| 未验证 | 真鼠标手感的最终确认需用户实机拖一次（自动化覆盖几何/速度/反馈计数，见 PR 报告 A1–A6） |
### 2026-10-21 — 新增一级域「功能」（功能模块启用/停用卡片，staged 语义）

本刀**新增 1 个一级能力域与 1 个持久设置的可见入口**（`feature_activation` 键与迁移
语义在期 1 地基里已就位：`pet/features.py` 清单、`pet/feature_activation.py` 快照/
待生效分层，本刀不改它们的 API）；不改任何既有键的默认值、归属与保存语义。
设计稿：`feature-modules` SPEC（§2 架构、§5.2 设置层、§9 已拍决策：侧栏新域
「功能」放「桌面组件」之后 + 「推荐套件」一键勾选）。

| 项 | 本刀口径 |
|---|---|
| 键 | `feature_activation`（`{"version":1,"enabled":[...]}`），**不是新键**：期 1 已进 `Config._initial_data`（默认 `None` = 未判定）、reload 白名单与 `_NULL_ACCEPTING_KEYS`。本刀只是给它第一个 UI 入口 |
| 归属 | 新增一级域「功能」（侧栏放「桌面组件」之后，图标 `template`）。**准入复核**：代表长期独立用户目标（模块级启用/停用，与任何单功能的参数调优不同层），自带 **5 个稳定分组**（生活/声音/智能/联动/系统，跟随 `features.CATEGORY_ORDER`，≥2 组的机器门 `test_new_top_level_domain_must_own_at_least_two_setting_groups` 过）；放现有域会把 14 张卡片埋进别的任务页，可发现性显著下降 |
| 页面形态 | 卡片列表（仿 `character_packs_page` 的卡片语言，复用 `settingsCard`/`settingLabel`/`settingHint` 令牌）：功能名、一句话 desc、开关；徽标 联网 / 可能要花钱/凭据 / 会拉起外部程序（取自 `FeatureSpec.needs_*`）。顶部说明条 + 常驻「重启后生效」提示；快捷按钮「推荐套件 / 全部开启 / 全部关闭」（纯 UI 捷径，只改 pending 集）。**卡片不是 SettingRow**（一个键装 14 个模块的集合，不是逐键偏好），与角色包卡片同口径 |
| default / 迁移 | 无迁移：老用户首次打开 pending 即迁移基线全集（`pending_enabled` 语义），无需迁移提示；合法空集不回退（`[]` 是用户明确选择的纯核心）；未知模块 ID 写回时原样保留（SPEC §4「不执行但保留」） |
| 保存时机 / commit_policy | `immediate` 但 **staged**：卡片开关只改内存 pending 集；`_write_config` 末尾统一 save 前委托 `FeaturesPage.write_to_config`——pending 与盘上 `pending_enabled` 不同才 `config.set`（未改动不 set，避免无谓写盘触发主进程 watcher），不自己 save、不调 `write_enabled`。取消/关窗不保存即丢弃。**生效时机是重启**（激活快照在启动早期冻结，页面如实写「重启后生效；当前正在运行的功能不受影响」） |
| 依赖呈现 | 硬依赖如实显示不强制拦：被勾选功能缺依赖时，在**被依赖者**卡下挂一行「××需要它才能用」（`features.resolve_dependencies` 判 blocked）；保存不拦（blocked 模块运行时自然不可用） |
| 搜索 | 卡片是普通 QWidget，**不进**搜索索引（索引 = `SettingRow` + `AuthorRow`，既有决定）；功能名经各自既有设置行可搜（天气→互动域行、抽签→互动域行等），与「命令类控件不进索引」同一纪律 |
| 侧栏预算 | 能力域 10 → 11：`SIDEBAR_ROW_HEIGHT` 34 → **31**（实测 800×560 下 11×31 余量 17px，与 10×34 的 19px 相当；间距 3 与行距 1 不动——压它们才是「拿所有域的呼吸空间换一个域」）。行高 pins（`test_settings_interaction_tabs` / `test_desktop_pet_features`）与域清单快照同步更新 |
| 恢复 | 无需恢复路径：失败面只有写盘失败，走既有设置窗关闭闸门；损坏配置值在用户未改动时一字不动 |
| 平台 / 变体 | 三端同建（模块清单是静态数据，无平台分支）；no-chat 变体的「本构建不支持」呈现是 SPEC 期 5 范围，本刀不做 |

准出对应：

1. **契约**：键、默认值、归属、披露层级（全部 primary）、保存与生效时机逐条见上表；
   旧键/旧入口/旧别名无迁移问题（键在期 1 已注册）。
2. **TDD**：`tests/test_settings_features.py` 12 例（页面装配 14 卡 5 组、staged 不落盘、
   有改动才 set / 未改动不 set、全部关闭 → 盘上 `enabled=[]` 不回退、依赖提示与不拦保存、
   未知 ID 保留、快捷按钮、取消丢弃）；侧栏/域契约快照（`test_menu_layout` /
   `test_desktop_pet_features` / `test_settings_interaction_tabs` /
   `test_settings_pet_tabs` / `test_settings_sidebar_and_chrome`）随新域同步。
3. **布局与可访问性**：无新增控件类型、无新增 QSS（复用卡片与 `ToggleSwitch` 令牌）；
   开关带 `accessibleName`（「启用<功能名>」）；默认窗口 11 域全部可见
   （`test_default_window_shows_every_domain_without_scrolling` 原判据不变）。
4. **跨平台**：产品代码无新平台分支；真实 GUI 验收仅本机 Windows，macOS / Linux 未跑（不推断）。
5. **视觉与文档**：本记录即变更记录。

### 2026-10-19 — 设置页搜索：↑/↓ 逐条翻命中（无新增设置项）

用户反馈「搜索结果不能用方向键上下翻」。审计：`eventFilter` 原本只吃 `Return`/`Enter`，
按回车循环；而浏览器查找栏 / VSCode / Windows 设置搜索都用 ↑/↓ 翻结果。

| 项 | 内容 |
|---|---|
| 交互 | 搜索框内 `↓` 前进、`↑` 后退、`Return`/`Enter` 前进（原行为不变）；第一条按 `↑` 回绕到最后一条 |
| 实现 | `_search_settings(advance: bool)` 改成 `advance: int` 步长（+1 / -1 / 0），取模自带回绕；单行 `QLineEdit` 的 ↑/↓ 没有默认行为，不与光标移动冲突 |
| 影响面 | 仅键盘交互，不新增/移动/删除任何持久设置键，配置 schema 零改动 |
| 测试 | `tests/test_settings_search_aliases.py` 新增 2 条（↓ 前进两条再 ↑ 退回；第一条按 ↑ 回绕到最后）；产品代码退回 HEAD 时两条都真红（计数卡在 `1/`） |

### 2026-10-18（第二轮）— 设置页搜索：Ctrl+F 聚焦 + 索引纳入「更新」页作者行（无新增设置项）

用户反馈「设置页找功能有点麻烦」。审计结论：搜索**本来就有**（侧栏搜索框 → 跳页 +
高亮 + 回车翻页），缺的是"不用鼠标"和"索引不全"，不是缺一层导航。

| 项 | 内容 |
|---|---|
| Ctrl+F | 设置窗内任意位置把焦点送进侧栏搜索框并全选（`QShortcut(StandardKey.Find)`，作用域 `WidgetWithChildrenShortcut`）。**不加任何新的过滤/隐藏行为** |
| 索引补全 | `_search_rows` = 标准设置行 + 「更新」页作者账号行（`settings_about.AuthorRow` 按 `SettingRow` 同形暴露 `label`/`hint_label`，排版不变） |
| 明确不做 | ①真过滤（只留命中行）——跳转式搜索更不容易把人困在空列表里；②侧栏命令类控件（恢复默认/保存并退出）进索引——既有决定，见本文件 2026-10-17 条 |
| 明确不做（提案、待用户定） | 把「语音」域拆成两个页内标签（43 行 / 单卡 28 行 / 内容高 2056 vs 视口 454）、「自动化与联动」拆标签（60 行 10 组）——数据支持，但会动标签契约与组描述覆盖，等用户点头 |
| 行数预算 | `modern_settings_dialog.py` 按惯例校准到实测（带日期注释） |

### 2026-10-18 — 新增「互动 · 快捷键」页内标签 + 3 个全局快捷键键（默认全空）

用户需求原文：「可以给 AI 对话 / 看看屏幕 / 截图提问这三个功能增加快捷键吗？默认空，
需要用户自己设置。」

| 项 | 内容 |
|---|---|
| 新增键（3） | `hotkey_open_chat` / `hotkey_look_screen` / `hotkey_screen_capture`，**默认 `""`（不绑）** |
| 作用域 | **全局**（主 `config.json`）：三个动作都是进程级的，不随每只宠不同；不进 `PER_PET_KEYS`（进了就是双真值，全局写盘会无条件剔除） |
| 归属 | 「互动」域的**第五个页内标签「快捷键」**（不新开一级域：侧栏在 800×560 下只剩 ~17px 余量，且新域须 ≥2 稳定组） |
| 默认安全性 | 空默认 = 未注册任何系统级热键，行为与加这个功能之前**逐位相同** |
| 归一化 | `pet/hotkey_spec.normalize()`：顺序/大小写统一，不认识或残缺一律清空——配置里不存脏值 |
| 必填判据 | 必须含至少一个修饰键（Ctrl/Alt/Shift/Win）：无修饰的系统级热键会抢走普通打字 |
| 独占失败 | Windows 全局热键表是独占的；`RegisterHotKey` 失败记 warning 并让该项不生效，不假装成功 |
| 平台 | 只有 Windows 能注册；其它平台设置项照常可见可存，但不注册（`hotkeys.is_supported()`） |
| 实现面 | 新增 `pet/hotkey_spec.py`（纯文本口径）/ `pet/hotkeys.py`（Win32 注册 + `WM_HOTKEY` 分发）/ `pet/settings_hotkeys.py`（三行）；`pet/platform_win.py` 加两个 ctypes 封装；`pet/app.py` 三处接线（启动装、外部配置变更重注册、退出注销） |

不复制动作实现：三个回调分别落到右键菜单同一条入口（`PetInstance.open_chat` /
`OverlayShell.look_at_screen` / `OverlayShell.on_screen_capture`）。

### 2026-10-17（第二轮）— 「互动 · 抽签」标签改名「趣味」+ 新增一级域准入守卫（无新增/删除设置项）

本刀**不改任何配置键、不改默认值、不改设置行**，改的是**页内标签名**与**准入判据的执行方式**。

| 项 | 内容 |
|---|---|
| 标签改名 | `pet/settings_interaction.py` 的 `TAB_LABELS` 第四项由「抽签」改为「**趣味**」。理由：她 2026-10-15 的归类要求是「抽签这个功能…归类为趣味」。**卡片/分组名仍是「抽签」** |
| 为什么不复开一级域 | 本文 2026-10-17 的首条记录已判【趣味】一级域不合格（新域须 ≥2 稳组、且为塞第 11 个域压缩侧栏间距会损害所有域的点击目标）。**标签名与容器层级是两件事**：改名不必重新过一级域准入 |
| 新增机器守卫 | `tests/test_settings_sidebar_and_chrome.py::test_new_top_level_domain_must_own_at_least_two_setting_groups`：逐域数 `SettingsSection`，**新增**一级域 <2 组即红；现存单组域（`文件识别`、`更新`）走快照豁免，并反向钉住"它们仍是 1 组" |
| 守卫有效性 | 按「旧红新绿」自证：临时把快照里的「更新」移出 → **1 failed**；恢复 → **1 passed** |
| 文档校正 | `docs/DEV-HANDOVER.md` §3.1 行数预算表按实测刷新（`window.py` 4671 / 4529；`modern_settings_dialog.py` 2535 / 2535） |

准出对照：契约（无新键、无迁移）✓；TDD（守卫先红后绿已证）✓；布局（默认 800×560 仍无滚动、侧栏仍 10 域）✓；跨平台（纯 Qt 文案）✓；视觉与文档（本节 + PR 报告 + `INDEX.md` 登记）✓。

### 2026-10-18 — 新增全局键 `todo_reminder_speak`（「待办提醒 → 语音播报」行）

本刀**新增 1 个持久设置键与 1 行设置项**（待办到点是否念出来），不改任何既有键的
默认值、归属与保存语义。证据见
[`PR-REPORT-TODO-VOICE-BROADCAST-2026-10-18.md`](PR-REPORT-TODO-VOICE-BROADCAST-2026-10-18.md)。

| 项 | 本刀口径 |
|---|---|
| setting_id / 行键 | `todo_reminder_speak`（行键与配置键同名，`pet/config.py::Config._initial_data`） |
| 归属 | 「自动化与联动」域 →「待办提醒」组第三行（排在总开关、提前量之后）。面板 `pet/todo_panel.py` **不复制控件**，底部深链文案补上「语音播报」 |
| 标题 / 说明 | 「语音播报」/「到点时把提醒念出来；音色 / 语速 / 音量与「语音报时」共用同一套（设置 → 语音），本项只控制开与关。免打扰期间不出声，也不在结束后补播。」 |
| default | `False`（**关**）。主动打扰型能力默认关，与 `voice_chime_enabled` / `festival_reminder_speak` 同口径；关着时用户可见行为与改动前逐字相同 |
| 保存时机 / commit_policy | `immediate`（随设置窗关闭的既有 `_write_config` 写回，不新增写盘路径）；保存后 `AppShell._sync_chime_service()` 使音频通道路由即刻生效，无需重启 |
| capability / 平台可用性 | 三端都创建，无平台分支。**实际出声**取决于合成后端是否可用（同语音报时：edge 需网络、SAPI 需本机语音包）；后端不可用时只降级成"有气泡没声音"，不影响提醒本身 |
| 依赖 | 依赖待办提醒总开关 `todo_reminder_enabled`（关掉时待办服务不跑，本键自然无效——`AppShell._todo_speak_wanted()` 是两个键的合取）；音频通道路由复用「语音报时」的音色 / 语速 / 音调 / 音量，**因此不新增任何语音参数键** |
| 迁移 | **新键**：老配置没有它 → 取默认关（升级用户呈现不变）；`Config.reload` 白名单与 `_bool_or_default` 归一同步登记（`tests/test_config_schema.py` 的两份快照钉住，字符串 `"false"` 不会被误开） |
| 恢复 | 无需恢复路径：失败面只有写盘失败（走既有设置窗关闭闸门）与"通道拿不到"，后者只丢声音不丢提醒 |
| 披露层级 | `primary`（就在「待办提醒」这一组里，不进任何折叠） |
| 默认值标记 | 行键与顶层配置键同名 ⇒ 按 `settings_default_marks` 的既有回落规则自动可比默认值，勾选后出现「已修改」标记与单项重置入口，无需登记新映射 |
| 通道生命周期 | `AppShell._chime_wanted()` 增加第五个消费者 `_todo_speak_wanted()`。**不接这一处就是死开关**：每次设置保存 `_sync_chime_service()` 都会把通道 `stop()` 并置 `None`，用户勾了开关却一声不响（同 2026-10-17 抽签语音那条产品阻断） |
| 文案单一来源 | 气泡与语音共用纯函数 `todo_reminder.fire_text()`，两处不会漂移；**不做**语音专用文案（也就没有文案模板键） |
| 免打扰语义 | 免打扰（含全屏等效）拦下的那一档**不出声、也不在结束后补播**：过期提醒突然出声比不提醒更糟，与通道 `speak(respect_quiet=True)` 的"入队即丢弃"一致 |
| 不做 | 不新增语速 / 音色 / 音量 / 音量倍增键（归属唯一：那三项是音频通道级真值）；不做语音专用文案模板；不做"只在桌宠不可见时才念"这类第二套触发规则；面板不加开关 |

准出对应：

1. **契约**：键、默认值、归属、依赖、平台可见性、披露层级、保存时机逐条见上表；旧键/
   旧入口/旧别名无迁移问题（新键）；失败路径（通道缺失、合成后端不可用）只降级为
   "有气泡没声音"。
2. **TDD**：`tests/test_todo_reminder.py` 先红后绿 6 例（开关关静音、开关开与气泡逐字
   一致、免打扰不补播、配置 round trip + 字符串布尔、builder 单源、设置页保存后
   `_chime_wanted()` 为真）；红证据为 `3 failed / 3 passed`（那 3 条绿的是"默认关"一侧
   的护栏），转绿后 `6 passed`。配置侧由 `tests/test_config_schema.py` 的两份快照 +
   归一化路径覆盖；`_chime_wanted()` 的既有五消费者用例族（
   `tests/test_voice_chime_service.py`）原样全绿。
3. **布局与可访问性**：无新增控件类型、无新增 QSS（复用 `ToggleSwitch` 与 `SettingRow`）；
   组内追加一行，行序断言（`tests/test_settings_page_guide.py` 的「待办提醒」组）不改；
   说明里写明"免打扰期间不出声、不补播"，搜索与 `accessibleDescription` 都带全文。
   `modern_settings_dialog.py` 行数预算按实测 2535 → **2539**（带日期注释，未静默放宽）。
4. **跨平台**：产品代码无新增平台分支；真实 GUI 验收仅本机 Windows，macOS / Linux 未跑
   （不推断）。
5. **视觉与文档**：本记录即变更记录；PR 报告
   [`PR-REPORT-TODO-VOICE-BROADCAST-2026-10-18.md`](PR-REPORT-TODO-VOICE-BROADCAST-2026-10-18.md)
   与 `docs/INDEX.md` 登记同步。

### 2026-10-17 — slot0 迁移「源清理」口径回正：清源与 `Config.save` 同一条规则，不丢数据改由备份承担

本刀**不新增/不删除任何配置键、不改默认值、不改设置页**；改的是**迁移与保存语义**
（`migrate_slot0_profile` 在目标档案已存在时的源清理口径），属本文适用范围。

| 项 | 本刀口径 |
|---|---|
| 被修的口径 | 2026-10-16 的 #289 把 `already-exists` 支改成"**不清源**"（源每宠键原样保留、登记在 `retained_keys`）。实测该口径**在盘上不成立**：`Config.save()` 对全局身份**无条件** `pop(PER_PET_KEYS \| SLOT_LOCAL_KEYS)`（`pet/config.py:2328`），下一次保存就把源里那批键抹掉——`retained_keys` 描述的是"保留"，用户拿到的是空配置（已用真 `Config.save()` 跑通复现）。而全局配置 + 槽档案同时装每宠值 = 规范禁止的**双真值** |
| 回正为 | `created` 与 `already-exists` **都清源每宠键**（全局 `config.json` 不留每宠键，只有一条规则）；`already-exists` 照旧**绝不写目标**（锁内复查 + `test_slot0_migration_never_overwrites_existing_profile` 逐字节钉死）。与 2026-10-10 那条"验证既有目标后清源"一致，也就是**回到 main 的既有口径**——`origin/main`（`056dc2a`）的 `pet/pet_profiles.py` 与合并基 `6a68570` 逐字节相同，"不清源"只是这个 PR 自己的改动 |
| 不丢数据由谁承担 | **备份**。`_backup_file` 在这条支路之前跑（`config.json.pre-slot0-migration.bak`，已存在则保留第一份、不覆盖）。清理前再验一次"这份备份**装的就是即将被清掉的那批值**"（`_backup_holds_values`，值逐条相等——比"键在不在"强）；若规范备份路径已被**另一份快照**占用（旧快照也能过键存在性校验），**不覆盖它**，另存时间戳恢复副本 `config.json.pre-slot0-migration-recovery-<毫秒>-<pid>.bak`，结果走新增字段 `recovery_path`。取不到恢复副本就**不清源**并返回 `backup-failed`——宁可不做，也不做不可恢复的删除 |
| 相对 main 的净增量 | **只有上面"恢复保证"那半边**（清源口径与 main 一致）。实测对照：同一现场跑在 `origin/main` 上，`already-exists` 同样清源、同样不覆盖旧备份，但**没有恢复副本**（连 `recovery_path` 字段都不存在）⇒ 规范备份被旧快照占用时当前每宠键**真丢 6 个**；本刀把这条路堵上 |
| 可诊断 | `already-exists` 结果：`retained_keys` = 未采用的源每宠键、`reason` 点名备份/副本文件名、另有一条 WARNING 写明路径与键名 |
| **明确不做** | 不引入任何新的持久键、不引入 `retain`/迁移框架；不改 `Config.save()` 的 `pop`（那是单真值的落地处）；**不**把源几何"补进"既有档案——「不覆盖目标」是已发布契约，所以本刀**修不了**"位置落回右下角"（覆盖层落点取自档案，全局 rx/ry 无读者，见下） |

准出对应：

1. **契约**：键/默认值/归属/依赖零变更；改的是保存与迁移语义，逐条见上表。失败路径
   仍走既有词表（`backup-failed` / `backup-invalid` / 锁类），其中 `backup-failed`
   在本刀新增一处触发点（恢复副本写不出）且**两个方向都不动**（源保留、目标不写）。
2. **TDD**：`tests/test_pet_profiles.py` 改写 1 例（原"不清源"契约改成"清源 + 可恢复"）、
   新增 3 例（与真 `Config.save()` 的一致性、旧快照占位时另存副本且不覆盖旧备份、
   取不到副本就不清源且目标不动）；消融（撤掉产品改动）**4 failed**，先红后绿在案。
3. **布局与可访问性**：不适用——本刀无 UI 改动（不新增/移动/删除任何设置行）。
4. **跨平台**：无平台分支（判据是文件与值，与平台无关）；验证仅本机 Windows。
5. **视觉与文档**：本记录即变更记录；同步改了 `pet/pet_profiles.py` 的模块头与函数
   docstring（清理口径、`retained_keys`/`recovery_path` 语义）、
   [`PR-REPORT-ZERO-PET-NOTICE-AND-SLOT0-MIGRATION-2026-10-16.md`](PR-REPORT-ZERO-PET-NOTICE-AND-SLOT0-MIGRATION-2026-10-16.md) §九（原报告 §二/§三 的"不清源"表述已更正）
   与 `docs/INDEX.md` 对应行。

### 2026-10-16 — 新增全局键 `allow_cross_screen`（「允许桌宠跨屏」行）

本刀**新增 1 个持久设置键与 1 行设置项**（多屏能力的总开关），不改任何既有键的默认值、
归属与迁移。

| 项 | 本刀口径 |
|---|---|
| setting_id / 行键 | `cross_screen`（配置键 `allow_cross_screen`，`pet/config.py::Config._initial_data`） |
| 归属 | 常规域（`settings`）→「窗口与系统」组，排在窗口旗标类（置顶 / 全屏隐藏 / 光标穿透 / 直播捕获）之后 |
| 标题 / 说明 | 「允许桌宠跨屏」/ `settings_pet_controls.CROSS_SCREEN_HINT`：开启后每块有桌宠的显示器各开一张窗口、可以拖到别的显示器上；关闭时全部宠只留在启动那块屏、拖不过去也不会多开窗口；**各宠原来记着的屏不会被清掉**，重新开启后仍回到各自那块屏；**重启后生效**。文案末尾逐字带 `GLOBAL_SCOPE_NOTE`，由 `SettingRow.set_scope_note` 削进行内标注（说明表仍是唯一来源），搜索索引与 `accessibleDescription` 都保留全文 |
| default | `False`（**关**）。关 = 单显示器口径与旧行为逐位相同：一张窗、一组控制器、拖不过缝 |
| 保存时机 / commit_policy | `immediate`（随设置窗关闭的既有 `_write_config` 写回，不新增写盘路径）；**生效时机是重启**——壳在构造时把该键**快照一次**（`OverlayShell._cross_screen_allowed`），运行期不重读，与 `stream_capture_mode` 同口径 |
| capability / 平台可用性 | 三端都创建（多显示器不是平台专属）；**非 overlay 拓扑（legacy 单窗 / 捕获模式）下置灰** + tooltip「仅单合成窗（overlay）拓扑生效」——legacy 的 `PetWindow` 自己就是一个真窗口、本来就能被拖到别的显示器，本键在那边没有第二个读点，摆着不置灰就是"改了没反应"的活开关 |
| 依赖 | 无前置开关；关闭态下**临时承载**在启动那块屏上的宠一个几何键都不写（屏归属与归属那块屏上的比例都保留），承载屏 == 归属的宠照旧逐次落盘（比例与有意换屏的屏名同一次原子写）——所以关掉再开回来回到各自那块屏的原位置，而单屏用户的普通拖动持久化不受影响 |
| 迁移 | **新键**：老配置没有它 → 取默认关（升级用户呈现不变）；`Config.reload` 白名单与 `_bool_or_default` 归一同步登记（`tests/test_config_schema.py` 的两份快照钉住） |
| 恢复 | 无需恢复路径：失败面只有写盘失败，走既有设置窗关闭闸门；置灰态下控件不可改，不产生半套状态 |
| 披露层级 | `primary`（就在首屏那一组里，不进任何折叠） |
| 默认值标记 | 登记在 `settings_default_marks`（出厂默认 `False` 可比），因此勾选后会出现「已修改」标记与单项重置入口 |
| 不做 | 不做"关闭时禁止写位置"（那会破坏单屏普通拖动持久化）；不做运行期热切换（重启级是刻意选择，避免勾一下当场多出/收掉窗口）；不把 `screen_name` 的归属语义扩成第二份真值（仍只有档案一处） |

准出对应：

1. **契约**：键、默认值、归属、依赖、平台可见性、披露层级、保存与生效时机逐条见上表；
   失败路径沿用既有设置窗保存闸门；旧键/旧入口/旧别名无迁移问题（新键）。
2. **TDD**：新增 `tests/test_settings_cross_screen.py` 5 例（默认关 + 保存 round trip、
   全局作用域标注与可访问说明、非 overlay 拓扑置灰 + tooltip、默认值标记与单项重置入口、
   四组搜索词命中）；配置侧由 `tests/test_config_schema.py` 的两份快照 + 归一化路径覆盖；
   行为侧（开关如何影响窗口数/跨屏路由/位置归属）在
   `tests/test_overlay_cross_screen_switch.py`（8 例，含**三个进程往返**证重启级与
   关闭→开启 round trip）。消融：撤置灰闸令 1 例红、撤作用域登记令 1 例红、撤壳侧闸门
   分别令 2/3/4 例红（逐条见 PR 报告 §三之五）。
3. **布局与可访问性**：无新增控件类型、无新增 QSS（复用 `ToggleSwitch` 与 `SettingRow`）；
   行序只在「窗口与系统」末尾追加一行（`tests/test_settings_ia_first_cut.py` 与
   `tests/test_settings_compat_layering.py` 的行序断言同步更新）；全局作用域标注挂在
   标签那一行、不额外占行；说明里含"重启后生效"与作用域全文，可搜索。
4. **跨平台**：无新平台分支（三端都建行）；置灰判据是既有的拓扑判定
   （`settings_pet_controls._is_overlay_topology`），不新增 `sys.platform` 分支。
   真实 GUI 验收仅本机 Windows，macOS / Linux 未跑（不推断）。
5. **视觉与文档**：本记录即变更记录；PR 报告
   [`PR-REPORT-PER-PET-MULTISCREEN-2026-10-16.md`](PR-REPORT-PER-PET-MULTISCREEN-2026-10-16.md)
   与 `docs/INDEX.md` 登记同步；`AGENTS.md` 多屏段落补上开关与屏归属语义。

### 2026-10-16 — 音乐播放器路径：`music_player_paths` 扩到四个播放器（**同一字典，不新增配置格式**）

本刀**不新增配置键、不新增设置页分组、不改保存语义**：`music_player_paths` 仍是同一个
字典键，成员从 2 个（`netease` / `qqmusic`）扩到最多 4 个（新增 `kugou` / `soda`），
**没有新增任何一层配置结构、没有迁移、默认值仍是 `{}` = 走自动搜索**。改的是：设置页该组
多了两行（同一折叠组内）、右键菜单音乐子菜单多了两条「打开…给主人放歌」入口。
证据见 [`PR-REPORT-MUSIC-PLAYER-PATHS-2026-10-16.md`](PR-REPORT-MUSIC-PLAYER-PATHS-2026-10-16.md)。

| 项 | 本刀口径 |
|---|---|
| 键集（准入） | `music_player_paths` 的允许键 = `music_players.player_keys()`（后端注册表键集），**不再写死两键**。归属唯一：主 `config.json` 里的进程级字典，不进 `PER_SLOT_SETTING_KEYS`（四个键同规，子宠页保存由设置进程的配置路由直写主配置） |
| 行键（准入） | `music_player_netease` / `music_player_qqmusic` **一字未改**（存量行键、搜索结果与用户熟悉的位置都保持），新增 `music_player_kugou` / `music_player_soda`；四个行键由注册表派生 ⇒ 注册表加播放器必然有行。行序 = 注册表序，检测行在后 |
| 披露层级 | 四行仍属既有的高级折叠组「播放器路径与标题格式（高级）」（非 Windows 上组名退化为「播放器路径（高级）」）——**披露层级未变**，只是组内多了两行 |
| 默认值与迁移 | 默认 `{}` 未变；**无迁移**：旧配置两个成员原样保留，新成员缺省即「走自动搜索」。回滚方向：把 `kugou` / `soda` 从代码摘掉后，磁盘上这两个成员会作为表外键被 `_clean_music_player_paths` 丢弃（静默清理、不报错，与旧版丢未知键同一行为） |
| 平台可见性 | 与四个歌词源开关不同，**路径行不做平台门**（路径输入四端都有意义；非 Windows 上搜不到即置灰并给出手填入口） |
| 保存语义 | 仍「关闭即保存」；保存时四个 picker 逐键读取，全空 = 回到自动搜索并清一次路径缓存。**保存语义未变** |
| 文案（必须写明的事） | 每个播放器行的说明与检测行说明都必须写明：这些路径**只影响右键菜单的「打开…给主人放歌」**，歌词走系统媒体会话、与本路径无关。理由：歌词取不到的用户最可能来这里改路径，改完还是没歌词——那属于「设置页把用户引到错误的修复路径」。检测行还须写明「每次点击都会重新搜一遍（上次没找到的也会再找）、会覆盖上面各行原有的内容、检测期间你自己改过的行会保留」 |
| 检测交互语义（第二轮） | 「自动检测」从"触发一次幂等预热"改为**显式重扫**：先 `music_players.clear_cache()` 作废旧结果（含负结果），再逐键预热，300ms 轮询只读缓存。三处必须与用户预期一致：① 只回填**从检测开始到现在文本未变过**的行（用户边等边手填的路径不被盖掉，并在结果里说明"已保留你填的内容"；检测前就有的旧路径允许被结果替换并说明"替换了检测前填的 X"）；② 仍在扫 / 超时未完成的格子报**未完成**（可重试），**不能说成「未找到」**；③ 补扫每键每轮有上界 `DETECT_MAX_RESCANS_PER_PLAYER = 2`，耗尽后**不承诺后台还有线程在跑**。**GUI 线程始终零扫盘**（只有后台扫描线程碰文件系统） |
| 检测预算 | 由写死 20s 改为 `DETECT_TIMEOUT_PER_PLAYER_SECONDS (20s) × len(PLAYER_KEYS)` = 80s。四键的浅扫被同一把 `_search_lock` 串行化，本机实测四键齐出 **21.66s（修订 A）/ 24.50s（修订 B）**，**两版都超旧预算**——不放大就会把找得到的播放器报成「未找到」。超时只是兜底：出齐结果立即收尾，不等满预算 |

准出对应：

1. **契约**：无新键 / 无默认值变更 / 无迁移（键集改为注册表派生本身就是"以后不再有键集漂移"的
   契约）；归属、平台可见性、保存语义三项未变；失败路径（手填路径不存在）**不变**：菜单置灰 +
   提示，绝不静默回退自动搜索。
2. **TDD**：`tests/test_music_player_settings.py` 先红后绿（前序执行方的取证日志
   `.scratch/music-player-paths/red-before.txt`：撤掉产品改动时 **19 failed / 13 passed**；
   接线后 **33 passed**，随后按审查补到 **35 passed**）；同批新增/改造
   `tests/test_music_player_detect_refresh.py`（**新文件 631 行 / 11 例**：显式重扫作废旧负缓存、
   检测期不覆盖用户手填、在飞扫描相容与有界补扫、超时区分未完成与没找到、GUI 线程零扫盘）、
   `tests/test_music_player_cache.py`（含注册表、真实安装布局命中、**版本挑选**：`cur_path` 压过更"新"的
   兄弟目录 / 数字版本降序 / 越界与破损描述回退、有界性、手填权威）、
   `tests/test_menu_layout.py`（8 例 + 默认布局期望补两键）、`tests/test_config_schema.py`（4 例，
   含 `reload()` 与重启往返）、`tests/test_sprite_menu_parity.py`（1 例，overlay 侧四条入口）、
   `tests/test_settings_pet_tabs.py` / `tests/test_settings_ia_first_cut.py`（高级行期望清单）。
   **本轮审查未复现红**：产品改动已落工作树（且审查期被同批执行方改过一版，见报告 §〇），
   不允许为取证回退产品代码，故红证据采用执行方日志；绿证据由审查方自己重跑（较早修订聚焦
   269 passed、当前修订聚焦 **327 passed**、ruff 全绿、文档门 160 passed）。
   **全量门 = 已过**：当前修订 `7792 passed / 15 skipped / 0 failed`（`full-final-ready.log`，
   命令见报告 §六）。历史口径已被替代：全量 #1（较早修订）1 failed / 7767 passed，唯一红是
   另一条线的计时 flake（已由 agent1133 改成同事件循环配对判据，独立 review 通过、mutation 能
   抓旧缺陷）；全量 #2 在 74% 处随会话退出被杀、无 summary。两者都不是当前结论。
3. **布局与可访问性**：真实 `windows` 平台插件下三档场景（900×760 明 / 900×760 暗 /
   720×500 + 1.5 倍字体）四行 + 检测按钮全部 `hint_clipped=False`、`inside=True`、
   `h_scroll_visible=False`（几何原文 `geometry.txt`，截图 3 张在
   `.scratch/music-player-paths/shots/`；**这批几何/截图取自修订 A**——行数与行高未变，
   但检测行说明文案在修订 B 改过）——**截图由父级复核**，本记录只登记数字与路径。
   新增行沿用既有 `SettingRow` 行壳与既有高级组，不新增控件形态；**检测的交互语义变过**
   （见上表「检测交互语义」），但它仍收在同一个按钮与同一个说明行里，没有新增控件。
4. **跨平台**：产品代码不新增平台分支（路径行不做平台门是**本刀的选择**，非能力差异）；
   检测的自动搜索与非 Windows 行为逐字节未改；macOS / Linux 真实 GUI **未跑**（不推断）。
5. **视觉与文档**：本记录即变更记录；`README.md` 补用户入口（四个启动入口 + 路径 ≠ 歌词，
   并在「发布状态」里明确标注**本轮候选、尚未发布**）；`docs/INDEX.md` 登记新报告并更新
   `SETTINGS-CHANGE-GATES` 与 `PR-REPORT-MUSIC-MULTI-ARTIST-2026-10-15` 两行的「何时必读」；
   `CONTEXT.md` 无新概念需要登记（"Runtime Disabled" 与"进程级键"都是既有术语）。

### 2026-10-16 — 设置页打磨收口：常规域两处归属调整 + 呈现层（无新增/删除设置项）

本刀**不新增、不删除任何持久设置**：配置键、默认值、归属唯一性、依赖与迁移零改动，
**行键一个都没动**。改的是设置页布局与呈现（本文适用范围里的「修改设置页布局」与
「平台可见性」中的分组可见性），逐项登记。证据见
[`PR-REPORT-SETTINGS-POLISH-2026-10-16.md`](PR-REPORT-SETTINGS-POLISH-2026-10-16.md)。

| 项 | 本刀口径 |
|---|---|
| 「光标隐藏时自动穿透」回主组 | 行键 `cursor_hidden_passthrough` 从"与直播捕获兼容同组"回到「窗口与系统」。理由：它与置顶 / 全屏隐藏同为**窗口旗标类偏好**，用户找它会先看这一组。**披露层级 = primary**（就在首屏那一组里，不进任何折叠）。行本身、文案与平台闸门（仅 Windows 创建）一字未改 |
| 「直播捕获兼容」独立高级组 | 行键 `stream_capture` 从「窗口与系统」拆出，单独成 `SettingsSection("直播捕获（高级）", advanced=True)`。**披露层级 = advanced + 折叠**：组描述只写一句"这一项做什么"（`SECTION_GUIDE`），重启级切换 / OBS 捕获方式 / 平台限制 / 作用域四段仍逐字留在**行内**（展开即见全文），搜索照旧可达（组标题与行内文案都入索引）。非 Windows 上该行不构造 ⇒ 该组在该平台为空、不出现（该平台常规域因此是 3 个区） |
| 跳转条门槛与判据 | 页内跳转条的判据从"显着那一拍的视口"改为"落定几何"，并把页内标签那一层（标签栏 + 容器 spacing）算进内容高。短页不摆跳转条的判据 = 「区数 ≥ 4」且「真实内容高 > 可用高」；真实内容高扣掉页尾留白（布局下外边距），可用高把跳转条自己占的那段加回来（显隐无关 ⇒ 只有一个不动点）。测试侧量法同步改为量**整块滚动内容**，不再拿常规域量临界带 |
| 表单阅读宽度 | 表单内容封顶 `CONTENT_READING_MAX_WIDTH = 800`（默认 800×560 窗口用不到）；「菜单」域自己声明 `contentMaxWidth=1240`。页头宽度改取**滚动视口宽**（有滚动条的页不再比内容宽出一条） |
| 作用域声明的位置 | 原先拼在灰说明末尾的那句（`（对所有桌宠生效）` / `此设置影响所有桌宠。`）拆成 `SettingRow.set_scope_note` 的独立标注：挂在**标签那一行**（不独占一行、不增加行高）。`accessibleDescription` 仍是"说明 + 标注"全文，搜索索引（`settings_search._row_text`）也读标注 ⇒ 搜「所有桌宠」照旧命中。**文案只有说明表一份来源**：`settings_pet_controls.GLOBAL_SCOPE_ROWS` 登记的是"从说明里削掉哪句、标注显示哪句"，不新写文案 |
| 侧栏密度与宽度 | 侧栏布局 spacing 9→6、导航行距 2→1：slot 页有两个重置按钮时 10 个能力域在默认 800×560 下装不下（「更新」被截在视口外）。侧栏宽度由固定 200px 改为**按字体度量取最小值**（`SIDEBAR_MIN_WIDTH` 仍是设计令牌与下限），1.5 倍字体下按钮文案不再被省略 |
| 重置按钮文案按作用域 | slot 页有两个破坏性动作，**两个按钮各自把作用域写在标签上**（「重置本宠设置…」/「重置全局设置…」）——靠 tooltip 区分等于让人猜；全局页只有一个动作，沿用「恢复默认设置…」，不自称"本宠"（那里没有多宠划分）。两个动作、两套确认文案、两个作用域的实现一字未改 |
| 图标呈现 | ① 切主题后按记录（`THEMED_ICON_ROLE` / `themedIconRequest`）重画导航 / 保存并退出 / 重置 / 搜索框 / 各页按钮的图标——图标是位图，换 QSS 不会自己变色；② 选中态 ink 与侧栏 3px 左条共用 `settings_selection_accent(dark)` **一个真值**，两档对选中底 ≥3:1（WCAG 1.4.11 非文本对比）；③ `save` 不再与 `back` 共用字形。右键菜单与聊天窗的图标路径逐字节未变 |
| 运行期应用图标 | 设置窗 `setWindowIcon(load_application_icon())`，图标从 `<_MEIPASS>/assets/icon.ico` 读（源码运行时取仓库根同一相对路径）。三端构建脚本各加一行 `--add-data`：`--icon` 只写**文件图标**，窗口图标不读它；漏这一行构建不报错、图标静默消失，故由 `tests/test_application_icon.py` 的打包契约测试守住 |

准出对应：

1. **契约**：无新键 / 无默认值变更 / 无迁移（`cursor_hidden_passthrough` 与 `stream_capture`
   两个键各自的行、文案、平台闸门逐字未动）；披露层级与分组归属的变更见上表前两条；
   搜索别名、行键、默认值标记覆盖率与依赖语义一字未改；失败路径不新增。
2. **TDD**：新增 `tests/test_settings_sidebar_and_chrome.py`（13 例：默认窗口 10 域全部可见、
   两种窗口尺寸下每域可达、放大字体不被裁、阅读宽度与页头同一条契约、紧凑窗不裁切、
   设置窗带应用图标、图标不可用时仍能开窗、侧栏宽度按策略跳过撑满控件）、
   `tests/test_settings_scope_notes.py`（13 例：声明从说明移入标注、重复调用不吞字、
   全局键行带标注、窗口级注入不丢、搜索仍命中、最坏组合不被压窄、标注不给行加高）、
   `tests/test_settings_theme_polish.py`（19 例：四档主题下四类图标的墨色、浅→深→浅往返、
   选中 ink 与左条同色且 ≥3:1、菜单/聊天窗图标不取选中强调色、每个记录了请求的消费者都
   画成设置窗墨色）、`tests/test_settings_compat_layering.py`（8 例：穿透行回主组、
   折叠组内文案完整、组标题可达、作用域标注可搜、紧凑宽度无横向滚动）、
   `tests/test_application_icon.py`（21 例：`_MEIPASS` 与源码根双候选、缺件/坏件回退空图标、
   无 QApplication 时不构造 QIcon、缓存不跨应用实例、三端脚本真的带了这一行且目标目录等于
   产品常量、多尺寸与生成器一致）。`tests/test_settings_page_guide.py` 新增/改造带用例
   （临界带改用三平台都 ≥4 区的「自动化与联动」、页内标签域两条新用例、量法改为整块滚动内容）。
   先红后绿证据：三端必红（非 Windows 腿模拟）4 failed → 31 passed / 9 skipped；
   撤掉本轮产品改动 2 failed → 40 passed；撤掉上一轮"当场推平再复核" 3 failed；
   撤 QGuiApplication 闸门 2 例红（含子进程真实崩溃 exit 3221226505）。
3. **布局与可访问性**：真实 `windows` 平台插件下四档窗口（800×560 / 1100×760 / 1600×900 /
   720×500 + 1.5 倍字体）× 明暗两档 × 10 个域全量截图（80 张，见
   `.scratch/settings-polish2/`）；默认窗口下 10 个能力域全部可见（「更新」不再被截）；
   标注挂在标签那一行、`setWordWrap(False)`（同一行两个可换行标签会让 Qt 的
   `heightForWidth` 退化成按几何求和，实测能虚高 103px）；最坏组合（最长标注 + 最长标签 +
   1.5 倍字体）在 720 最小窗口下仍有约 15px 余量，由用例盯住。
4. **跨平台**：产品代码新增的平台判据只有运行期图标的路径候选（`_MEIPASS` vs 源码根，
   与平台无关）；`cursor_hidden_passthrough` / `stream_capture` 的 `sys.platform` 闸门
   **一个字没动**（非 Windows 上常规域仍是 3 个区，本轮只让测试不再拿它量临界带）。
   非 Windows 腿用「pytest 初始化之后替换 `sys.platform`」模拟（边界：按 `os.name` 分支的
   模块级常量换不掉，已知且已记录）；macOS / Linux 真实 GUI **未跑**（不推断）。
5. **视觉与文档**：本记录即变更记录；证据报告
   [`PR-REPORT-SETTINGS-POLISH-2026-10-16.md`](PR-REPORT-SETTINGS-POLISH-2026-10-16.md)
   与 `docs/INDEX.md` 登记同步；`ONEDIR_PACKAGING.md` 新增「运行期应用图标」一节；
   `SETTINGS-INFORMATION-ARCHITECTURE-2026-08-27.md` 补「后继变更（2026-10-16）」记录
   常规域这两处归属调整（历史行不回写）；`CONTEXT.md` 无新概念需要登记。

### 2026-10-12 — 游戏帧率的权限模型改为「一次性加入 `Performance Log Users` 组」（取代下一条）

下一条的「按需 UAC 独立助手」已整体归档（源码、测试、原生工程、随包资源移入
`.scratch/product-fps-uac-20261011/archived-uac-helper/`，产品与打包不再引用）。
原因：常驻提权进程 + 自产未签名原生程序 + 跨进程授权协议，维护面和安全面都远大于
它解决的问题。

| 项 | 本刀口径 |
|---|---|
| 权限模型 | 用户在设置页点「授予采集权限…」→ 系统弹**一次**管理员授权窗口 → 以管理员身份执行 `Add-LocalGroupMember -SID S-1-5-32-559`，把**当前账户**加入 `Performance Log Users`。桌宠本体始终普通权限：**不常驻提权进程、不装服务、不改注册表** |
| 实现 | `pet/fps_permission.py`：按 SID 定位组（与系统语言无关）；**当前用户身份取自进程令牌**（`GetTokenInformation(TokenUser)` 的 SID，不信 `USERNAME`/`USERDOMAIN` 环境变量），SID 过严格正则（只含数字与连字符）才进脚本，脚本里不出现任何用户可控文本；两层 PowerShell 都用 `GetSystemDirectoryW` 下的绝对路径；内外两层走 `-EncodedCommand`；管理员脚本自带执行期限（等待上限前 10 秒），超时后才批准的 UAC 不加组；已是成员视为成功（幂等）；只有原生 `ERROR_CANCELLED` 才算 `cancelled`，其余启动失败单独报错 |
| 设置行 | 灵动岛页帧率段下一行 `game_fps_permission`（**仅 Windows 创建**，跟随帧率开关显隐）。**没有配置键、不写盘**；状态用进程内 API 现查（`CheckTokenMembership` 只认**已启用**的组；`NetLocalGroupGetMembers` 按 SID 查账户实际组成员关系；不起子进程，不卡设置页）。授权任务是设置进程内的后台线程（同一时刻只跑一个），GUI 用挂在对话框上的 `QTimer` 轮询回填。**设置页默认是独立进程**：关掉设置页即结束等待线程（已拉起的 UAC/管理员进程不受影响），重开后以账户实际组成员关系判「待重新登录」，不靠内存；加组幂等，重复授权无副作用 |
| 状态口径 | 三态：已具备（当前令牌含该组）／已授权待重新登录（账户已在组里，跨设置进程判得出，但组成员关系只进**新登录令牌**）／未授权。**不把"已加入"说成"已能采集"** |
| 哪些路径不许弹授权窗口 | 只有用户点那个按钮才弹；开关、开机恢复、切目标、重试一律不弹。权限类采集失败仍是终态不自动重试 |
| 撤销 | 文案写明：在「计算机管理 · 本地用户和组」把自己移出该组 |
| 已验 | `tests/test_fps_permission.py`（SID 校验拒 ASCII/弯引号注入、四种引号全拒、绝对路径、过期检查先于加组、退出码映射、超时 = `unknown` 且不记已授权、进程级状态）、`tests/test_settings_fps_permission.py`（Windows 创建/非支持平台不创建、显隐、三态按钮、成功/取消/错误/未知/异常回填、同进程内授权中关闭销毁再重开接上结果且只跑一次、已结束结果在重建后回填、待重新登录跨对话框保留、状态查询不起子进程、不写配置；`query_status` 用账户实际组成员判跨进程「待重新登录」）；本机真跑：令牌 SID 合法、`CheckTokenMembership` 返回 False、`account_in_group` 返回 False → `missing`（对照：同函数查 Administrators 组返回 True，查 Users 组返回 False），耗时约 8 ms；生成的内外两层脚本经 PowerShell Parser 0 语法错误，过期分支真跑退出码 3 |
| **未验** | 真实提权加组（本机从未执行）、重新登录后真实 ETW 会话、任何真实帧读数；真实独立设置子进程关闭/重开的端到端（单测只覆盖同进程重建 + 组成员真值函数） |

### 2026-10-11（追补，**已被上一条取代**）— 游戏帧率的权限模型改为「按需 UAC 独立助手」

本刀**不动任何设置键、不动设置页布局**，只登记一条**权限模型变更**（设置页文案与交互
口径的输入）。它取代本文件同日游戏帧率条目、以及 `PR-REPORT-GAME-FPS-2026-10-11.md`
早先「把用户加进 `Performance Log Users` 组 / 桌宠以管理员运行」的二选一建议。

| 项 | 本刀口径 |
|---|---|
| 权限模型 | **不加组、不把桌宠整体提权**。改为**按需 UAC 独立助手**（随包 `resources/fps-helper/`）。**模型是**：设置页给出一个明确的「授权本次采集」操作 → 主进程先弹自己的确认 → 用户确认后才 `runas` 拉起助手读 ETW。授权在**本次 FPS 明确开启期间**有效，关功能 / 退出桌宠即退出助手，**不保留跨重启权限** |
| 持久化 | **不持久化"已获权限"**：磁盘上的 `island_metrics` / `game_fps_*` 只表达功能意愿，**不构成授权**；授权是当前进程实例/会话内的短期状态，去重、可取消，旧磁盘消息不得启动授权 |
| 哪些路径不许弹 UAC | 开关、开机恢复、切游戏目标、隐藏/显示、暂停恢复、重试退避**一律不弹**；只有用户点那一个操作才弹。用户在 UAC 上点"否"= 取消，**不重试、不循环弹窗**，等待再次点击 |
| 依赖与恢复 | 未授权时 `session_factory` 抛异常、卡片写**「需要授权」**（不摆假数字、不显示 0）；权限类失败仍是**终态不自动重试**。已经在 `Performance Log Users` 组里、普通权限就能采的机器**不经 UAC**（不强制提权） |
| 必须如实说的常驻事实 | 授权期间助手是**一个常驻进程**（暂停采集时也在，只停 ETW 与后端）。设置页文案**不许**写"零开销 / 零进程" |
| 代码状态（**接线已完成 ≠ 权限已验证**） | 传输层（`pet/fps_elevation_transport.py`：授权控制器 / 状态 / 取消 / 去重 / 会话适配）与请求线（`pet/fps_authorization.py`：主进程 `QLocalServer` 服务 + 设置进程异步客户端 + 主进程真确认框 + "已授权才走提权助手"的分发）都已实现并有独立测试；**设置页接线已完成**——灵动岛页帧率段下两行：只读状态行 `game_fps_authorization` + 动作行 `game_fps_authorize`（按钮「授权本次采集…」），点它只向主进程发一条本机请求、由**主进程**弹确认框，状态每 2 秒轮询一次且**只在帧率段开着时**跑。**两行不是设置项**：没有配置键、不写盘，"不持久化已获权限"因此在设置面也成立。指标行那句"首次使用可能需要在系统里授予相应权限"**保留**——普通权限机器（已在 `Performance Log Users` 组里）本来就照常出读数、不必授权。**仍未验**：真实 UAC 提权、真实 ETW 会话、任何真实帧读数（本机从未执行过 `runas`）。取证见 [`PR-REPORT-GAME-FPS-2026-10-11.md`](PR-REPORT-GAME-FPS-2026-10-11.md) §十 |
| 边界 | 助手是本地构建的**未签名**候选（UAC 显示未知发布者）；**真实 UAC 提权、ETW 采集与任何真实帧读数本机均未验证**。打包侧三道校验与这一处边界见 [`ONEDIR_PACKAGING.md`](ONEDIR_PACKAGING.md)「按需 UAC 采集助手」、[`PR-REPORT-GAME-FPS-2026-10-11.md`](PR-REPORT-GAME-FPS-2026-10-11.md) §九 |

### 2026-10-11 — 游戏帧率段：`island_metrics` 新增 `fps` 成员 + 2 个进程级目标键

本刀**新增 1 个岛指标成员与 2 个持久设置键**（3 行设置：1 个指标开关 + 2 个跟随设置），
**不动**任何既有键的默认值、归属与迁移。后端来自官方 PresentMon 独立程序（随 Windows
包分发，见 [`ONEDIR_PACKAGING.md`](ONEDIR_PACKAGING.md) 的「随包分发的第三方二进制」）。

| 项 | 本刀口径 |
|---|---|
| 新增键 | `game_fps_target_mode`（枚举 `foreground`（默认）/ `process`）与 `game_fps_process`（默认空）。**都是进程级（全局）键**：不在 `PER_SLOT_SETTING_KEYS` 里，岛与采集链路一律读主配置；子宠页由设置进程的配置路由直写主配置（`settings_slot_config` 的 2026-10-09 口径），**因此不置灰**——这次没有"改了等于没改"的行 |
| `game_fps_process` 的准入形态 | 只存**一个纯 exe 名**（如 `game.exe`）。归一化四步且幂等（取最后一段路径 → 只取第一个空白段 → 剥引号并从首个非法字符处截断 → 限长 120）：路径分隔符、空白、引号与命令元字符（分号 / 与号 / 竖线 / 美元符 / 反引号 / 尖括号 / `^` / `%` / `*` / `?` / 冒号）全部不合法。这是**安全契约**而非排版洁癖——该值只与进程镜像名比对，**永不拼进命令行、永不 shell、永不作为程序启动**；空 = 没有指定（不是"随便挑一个帧率最高的程序"，设置页文案明说） |
| 新指标成员 | `island_metrics` 的 `fps`（行键 `island_fps`，label「灵动岛指标 · 游戏帧率」）。**默认关**（`island_metrics` 出厂仍是空列表）——升级用户不会突然多出一段；开启才启动采集，关闭/折叠/隐藏/退出都停 |
| 归属 | 「灵动岛」页 → 「桌面组件」组，与其它内置指标行**同层级、同风格、同可见性依赖**（同一个 `SettingRow` 装配、同一个「灵动岛指标 ·」前缀、同一套 island_on × info_on 门）。两行跟随设置只在帧率段开启时显示（与「延迟探测间隔」跟网络开关同规） |
| 依赖与恢复 | 依赖链：岛可见 × 信息槽开 × 帧率段勾选 → 才采集。能力缺失（非 Windows / 内置采集程序不在）→ 段**不占位**、卡片写原因；权限被拒 → 卡片写真实原因（不拿假读数顶上），且**权限类失败是终态不重试**（显式重开或改设置才重试），失败路径不新增阻塞 |
| 契约完整性 | 平台差异（仅 Windows，其余平台保持行 + 说明「不支持」，不隐藏）、保存时机（随设置窗关闭的既有写回，不新增路径）、迁移（两个键都是**新键**：老配置没有它们 → 取默认，出厂默认与重置共用 `Config._initial_data()`，没有第二份真值）、搜索别名（`帧数` → `island_fps`；关键词 FPS/fps/帧率/帧数 四条实测命中）、默认值标记（`island_fps` 进 `NO_DEFAULT_ROWS`——它是 `island_metrics` 的**列表成员**，没有单一标量默认值，与另四个岛指标行同归类） |
| 文案纪律 | 三行都写明"这是游戏的 Present 帧率、不是桌宠动画帧率、不是显卡占用推算"，并如实写"首次使用可能需要在系统里授予权限""有一定开销（多少以实机测量为准）"——**不承诺零开销**，不把未授权的机器说成"暂时没有数据" |

准出对应：

1. **契约**：键、默认值、归属、依赖、平台可见性、失败路径逐条见上表；两个键都是新键，
   无旧键/旧入口/旧别名迁移；默认关 + 默认空目标 ⇒ 存量用户行为逐位不变。
2. **TDD**：`tests/test_settings_game_fps.py`（606 行）在**公开 seam**（真实
   `ModernSettingsDialog` + 真实 `Config`）上覆盖配置准入（`fps` 成员、枚举归一、
   纯 exe 名归一含路径/参数/引号/元字符/限长/幂等、reload 与 `set()` 往返、出厂默认
   与重置）与设置页（三行存在与文案口径、下模式启用态、岛 × 信息槽 × 帧率三条依赖
   显隐、保存写回保既有指标序 + fps 追尾、搜索四词、默认值标记与单项重置、子宠页
   可编辑且落主配置、窄窗与放大字体布局）；配套快照文件同步更新
   （`tests/test_settings_default_marks.py` 的 `NO_DEFAULT_ROWS`、
   `tests/test_settings_copy_lint.py` 的 `island_fps` 白名单）。后端与岛侧的用例见
   `.scratch/product-game-fps-20261011/HANDOFF.md`。
3. **布局与可访问性**：真实 `windows` 平台插件（**不是 offscreen**）下四种组合实测
   （900×760 明色 foreground、900×760 明色 process、1200×820 暗色 process、
   720×560 暗色 + 1.5 倍字体），几何断言全过（行不越出视口、滚到底后可见、
   程序名输入框装得下自己的内容、标签说明无纵向裁切）；证据脚本
   `.scratch/game-fps/real_plugin_layout_probe.py`，截图
   `.scratch/game-fps/settings_capture.py` → `.scratch/game-fps/shots/*.png`（四张）。
   下拉与输入框宽度按字体度量给最小宽度，窄窗由 `SettingRow` 的响应式换行接管。
4. **跨平台**：产品代码无新平台分支（判据是 `sys.platform`，已有的能力判定路径）；
   非 Windows 上**保留行并说明原因**（"只在 Windows 上有这条采集能力"），不隐藏、
   不假装支持。真实 GUI 验收仅本机 Windows，macOS / Linux 未跑（不推断）。
5. **视觉与文档**：本记录即变更记录；`ONEDIR_PACKAGING.md`（后端随包与两道构建门）、
   `THIRD_PARTY_NOTICES.md` 第 6 节（MIT 许可随包）、`docs/INDEX.md` 与
   `docs/PR-REPORT-GAME-FPS-2026-10-11.md`（本次交付证据）同步；`CONTEXT.md`
   无新概念需要登记（"Present 帧率"的口径写在 `pet/game_fps.py` 与设置页文案里）。

### 2026-10-10 — 终审修复批：全局 reset 入口 / 开机自启权限 / 死开关退役

本刀**删除 1 个持久设置的可见入口**、**摘除 1 处置灰**、**新增 2 个命令类入口**，
没有新增设置键、没有改默认值/归属/依赖/迁移。

| 项 | 本刀口径 |
|---|---|
| 全局 reset 无 UI 可达 | 设置页所有产品入口都带 `--instance slot-N`（含 slot0），侧栏原先只有一个「恢复默认设置…」按钮 → 走 `SlotRoutedConfig.reset_to_defaults`（本宠），而**已经在实现里活着的全局 reset 在产品 UI 上完全不可达**（只有手工命令行 `--settings` 能到）。修法：slot 页侧栏给出**两个动作**——「恢复默认设置…」（本宠，原按钮与文案逐字不变）与新增「恢复全局默认…」；全局动作落在 `settings_slot_config.global_config_of(config)`（= 路由视图背后的那份 `config.json`，显式全局身份，**不新建第三个 Config 实例**），文案复用既有的 `RESET_HEADLINE / RESET_KEPT / RESET_BODY`。作用域由 `resolve_reset_scope(host, scope)` 显式传递（缺省仍按配置面判，兼容既有调用面） |
| 「开机自启」在 slot0/子宠页被误禁 | 旧判据 `if config.instance_id` 在 slot0 拿到显式身份（`slot-0`）后把**主宠自己的页面**也禁掉，tooltip 还写「仅主桌宠可设置」→ 指向用户正站着的地方。修法：判据退场，控件在任意宠的页面都可编辑，tooltip 与行说明改为一句话讲清作用域（「影响所有桌宠：系统登录项只有一份。」/行 hint「（影响所有桌宠）」）。`sync_system_autostart` 只在**全局**作用域收敛 OS 登录项（本宠作用域一个全局键都没重置，去写 OS 就是把用户没改过的登录项改掉） |
| 「一键退出子肥鱼」静默 no-op | 这是**全局**动作，但写者按身份字符串真值回填 target：slot0 的 `slot-0` → `target=0`，而两个消费者都把非 `None` target 当**子槽**去 `_spawned` 里找（主 sprite 不在其中）→ 点了没反应。修法：新增 `settings_slot_config.is_main_identity(instance_id)`（判据 = slot 号，与 `app.py` 的 `slot_id in (None, 0)` 同源），主身份 → `target=None`（全部）、子宠 → 该子槽；按钮的 enable 判据同源（主宠页可用，子宠页置灰 + 指向托盘的真实可达提示） |
| 死开关退役 | `spawn_inherit_dynamic_island`（「生小肥鱼继承灵动岛」）在设置页可编辑、写主配置，但**唯一行为读点** `slot_manager.seed_slot_config_from_main` 生产 0 调用点，新 spawn 只拷 `PER_PET_SETTING_KEYS`（不含该键），岛本身是进程级单例读主配置 → 开关两态在运行期没有任何差别。整块退役：控件创建、设置行、保存写回、域 claim 四处一并删除；**键本身的清洗/出厂默认保留**（旧键按迁移纪律读入即弃，不新增第三份真值，`Config` 一处未动） |
| 文案与实现相反 | 「一键退出子肥鱼」行说明写「并删除它们的配置、会话与待办数据」，实现保留（`_remove_spawned_sprite` / `clear_spawned_pets` 只出活跃清单）→ 改为「它们的档案、设置、会话与待办数据全部保留，随时可以再生成」；「播放速率」行写「控制所有桌宠动画的播放速度」，而 `playback_speed` 在 `PER_PET_SETTING_KEYS` 内且不在窗口级集合里 → 改为每宠口径 |
| 设置进程消费端 | 两个消费者（`overlay_shell._consume_settings_command`、`app._consume_settings_command`）语义**不改**：`target=None` 本就是"全部子肥鱼"。捕获模式下静默无效是**有意行为**（legacy 拓扑没有子宠可退，见 `PR-REPORT-STREAM-CAPTURE-PHASE-A-2026-10-07.md`），本刀未动 |

准出对应：

1. **契约**：删除的键 `spawn_inherit_dynamic_island` 的去向已写明（读入即弃、清洗与
   出厂默认保留、不再有 UI 与写回）；新增的两个入口是**命令**（本文准入清单明确排除
   命令类进入设置行，它们与「保存并退出」同区的侧栏按钮）；无新键、无默认值/归属/迁移
   变更；失败路径不新增（全局 reset 失败仍弹告警且不关窗）。
2. **TDD**：`tests/test_settings_reset_defaults.py` 新增 3 例（两个作用域都在、全局动作
   真的重置全局面且不动每宠档案/活跃集合/凭据、本宠动作不吃全局）+ 改造 2 例（OS 收敛
   只在全局作用域）；`tests/test_settings_subslot_autostart.py` 重写为「任意宠都可编辑
   + 作用域明示 + 子宠页保存落主配置」；`tests/test_settings_and_resources.py` 新增
   `target=None`（含 `slot-0` 身份）、子宠页提示可达、行文案不承诺删除三例；
   `tests/test_settings_pet_tabs.py` 的标签行表随删除同步。先红后绿证据在
   `.scratch/product-final-fix-product-wiring-20261010/`。
3. **布局与可访问性**：slot 页侧栏多一个同风格按钮（无新增控件类型、无新增 QSS）；
   行序只少了被删的那一行；置灰摘除只影响 `setEnabled` 与 tooltip。
4. **跨平台**：无新平台分支（判据只读身份与配置面）。
5. **视觉与文档**：本记录即变更记录。

### 2026-10-10 — 第三方灵动岛组件：设置页组件行 + 配置准入的声明源

- **新增的不是新设置项，而是既有项 `island_metrics` 的行集合**：声明清单里有哪些组件，
  设置页「桌面组件 → 灵动岛指标」就多几行（与内置段行**同层级、同风格、同可见性依赖**：
  同一个 `SettingRow` 装配、同一个「灵动岛指标 ·」前缀、同一套 island_on × info_on 门）。
  勾选/保存仍写同一个 `island_metrics` 列表，顺序规则不变（已有且仍勾的按原序在前，
  新勾的按典范序追尾；典范序 = 内置段 + 组件按清单扫描序）。
- **准入的真源是声明清单**（`pet/island_extension_host.py` 读出的静态 JSON metadata），
  **不是运行期注册表**：主进程与独立设置进程读同一份，所以"设置进程保存一次就把用户的
  组件偏好清掉"这类跨进程分歧不可能发生（准入不看"谁在本进程注册过"）。
- **行只读静态 metadata**：设置页不 import 任何组件代码（provider），所以组件是"暂缺
  文件"还是"文件坏了"在设置页上都只是文案差别，不存在执行第三方代码的窗口。
- **停用 / 暂缺 / 卸载三态**：停用 = 取消勾选（保留声明与偏好、不采样、不撤阈值）；
  暂缺 = 清单在而 provider 文件不在（**行照旧可勾**，hint 写明"这份偏好会保留，但当前
  不采样也不在岛上显示"）；卸载 = 删组件目录（行消失、阈值随声明撤回）。
- **准出对应**：1）契约——无新键、无默认值/归属/迁移变更；组件的 label/hint 来自组件
  自己的声明（`label` / `source` / `provider`），失败路径不新增。2）TDD——
  `tests/test_island_extension_chain.py` 覆盖行存在与 label 口径、勾选保存、重启读回、
  与内置行的先后序、停用不撤阈值、跨进程设置路径只读不执行（独立解释器）；
  全部先红后绿（隔离副本消融证据在 `_plan` 外的本地 `.scratch/`）。3）布局与可访问性——
  无新增控件类型、无新增 QSS、无行序变化（组件行追加在内置行之后，无组件时设置页
  与从前逐像素相同）。4）跨平台——无新平台分支（目录与 JSON 都是标准库）。
  5）本记录即变更记录。

### 2026-10-10 — 固定身份与唯一配置归属

- 所有拓扑的 `slot-0..128` 设置/运行配置使用 `SlotRoutedConfig`：每宠偏好、位置与朝向只写对应 `config-slot-N.json`，全局功能只写 `config.json`；显式空身份恒为global。raw slot Config整表保存拒绝。
- slot0迁移先备份、纯快照迁移清洗抽档案、验证既有目标后清源；跨文件非事务，失败可重跑且坏目标不清源。旧dirty global不能把每宠键写回。
- 本宠reset保位置、身份、active与共享历史；global reset不写任何profile/几何/active，AI密钥保留。profile代次侧车的pending reset阻普通旧写，新reader也不得越过partial；显式reset可恢复。
- 碰撞world四参数仍全局消费，本批不移键、不改求解。没有新增设置键或第三真值。
- 当前证据见本地 `.scratch/product-slot0-implementation-20261010/`：作用域/迁移/旧token/reset/三档案恢复/捕获/菜单派发相关用例；真实GUI、全量、性能与最终产品双审尚未进行，不以offscreen代替这些门。

### 2026-10-09 — 子宠设置页的配置读写路由（架构级死开关修复）

本刀**不新增、不改动、不移除任何设置项**：配置键、默认值、归属、依赖与迁移零改动；
改的是**保存语义与置灰可见性**（本文适用范围里的「保存语义」与「平台可见性」中的
身份可见性）。键集、行键、搜索索引、默认值标记表一个都没动。

| 项 | 本刀口径 |
|---|---|
| 问题 | overlay 拓扑下右键子宠 → 桌宠设置跑在独立设置进程里（`--instance slot-N` → 读写 `config-slot-N.json`），而运行期只有 `PER_SLOT_SETTING_KEYS` 的键逐宠取源（`overlay_shell._SpriteConfig.get`），**其余键一律读主配置**。于是子宠页上「语音报时 / 节日 / 待办 / 灵动岛 / 菜单外观 / 窗口级 7 键 …」约百行：保存成功、回显正确、运行期零效果。窗口级 7 行还标着「（对所有桌宠生效）」——实际对所有桌宠都不生效 |
| 修法 | 设置进程的配置面按 key 分流（新增 `pet/settings_slot_config.py`）：分流键 → slot 文件，写走既有 `overlay_spawn_state.write_slot_setting` 的原子单键写（保留 `user_customized` 语义）；其余键 → 主 `config.json`，落盘遵守 **reload → set → save**（`Config.save` 是整表写，不先重读会盖回主进程/托盘的并发改动）。装配点是 `ModernSettingsDialog.__init__` 的配置入口（控件从配置构造，路由必须在构造前就位，否则初值仍来自 slot 文件的无效快照） |
| 分流范围 | 仅 **overlay 拓扑下的 slot 身份**。主宠设置进程（无 `--instance`）与 legacy 单窗（含捕获模式）原样返回同一个配置对象、行为逐位不变——legacy 里那只宠读的就是自己那份 `config-slot-N.json` 的**全部**键，分流反而会让它的设置失效 |
| 键集单一来源 | `PER_SLOT_SETTING_KEYS` 从 `overlay_shell.py` 挪进零 Qt 的 `overlay_spawn_state.py`（独立设置进程禁止导入 overlay_shell：会连带素材库/ffmpeg/托盘），壳侧改为引用它；`tests/test_settings_slot_config_route.py` 用 `is` 钉住两侧是同一对象。分流键集 = 该集合 ∪ `{"collision_enabled"}`（它有专属逐宠读点 `read_slot_collision_enabled`，写主配置既改不动这只宠也会改掉别的宠的继承值） |
| 恢复默认 | `SlotRoutedConfig.reset_to_defaults` 只重置 slot 身份文件，**主配置一个键都不碰**。未闸住时 `Config.reset_to_defaults` 的整表语义会打到所有桌宠共用的主配置上（消融实测：`pet_opacity` 66→100、`voice_chime_enabled` True→False） |
| 置灰摘除 | 原先因「改了等于没改」置灰的 7 处恢复可用（清单见下）；`settings_widgets.mark_main_pet_only` / `MAIN_PET_ONLY_TOOLTIP` 随之无消费者，整块删除。**仍在置灰**（理由与本问题不同）：开机自启（OS 登录项，`settings_pet_controls`——**2026-10-10 已改**：任意宠可编辑 + 行内明示"影响所有桌宠"，见本文件最上面那条记录）、直播捕获兼容（拓扑输入 + 捕获模式下 spawn 入口本就拒绝，`tests/test_stream_capture_copy.py` 另钉）、harness 的 desktop 平台项 |
| 窗口级 7 行 | 「（对所有桌宠生效）」标注保留——路由接通后它变成真话 |
| 不做 | 不改 `PER_SLOT_SETTING_KEYS` 内容、不改 slot 迁移/落种逻辑、不改 `settings.lock` 机制、不改 `collision_enabled` 的专属读点、不给分支加设置项 |

置灰摘除清单（每组同一句理由：进程级键 + 子宠页曾写 slot 文件 + 运行期只读主配置）：

| 位置 | 键 |
|---|---|
| `settings_music.py` 播放器路径两行 + 「自动检测」按钮 | `music_player_paths`（右键菜单与 `music_players` 读主配置） |
| `settings_music.py` 浏览器媒体会话 | `music_browser_media_enabled`（歌词源解析读主配置） |
| `settings_music.py` foobar 两行 | `foobar_lyrics_enabled` / `foobar_title_format`（歌词源解析读主配置） |
| `settings_network.py` 指标四开关 + 探测间隔 + 菜单入口 | `island_metrics` / `network_probe_interval_seconds` / `network_info_menu_enabled`（采样器/岛/右键菜单读主配置） |
| `settings_quiet.py` 免打扰两行 | `quiet_minutes_default` / `quiet_also_on_fullscreen`（右键菜单命令、全屏联动、托盘读主配置） |
| `settings_weather.py` 天气三行 | `weather_enabled` / `weather_city` / `weather_city_list`（右键菜单与「查看天气」读主配置） |
| `modern_settings_dialog.py` harness 自启开关 + 目标下拉 | `harness_autostart` / `harness_launch_target`（服务拉起读主配置） |

准出对应：

1. **契约**：无键/默认值/归属/依赖/迁移变更；搜索索引、行键、默认值标记覆盖率与
   页内分组一字未改。失败路径不新增：保存失败时的报错路径仍是设置进程启动时那份
   slot 文件路径（两份文件同目录，未变）。
2. **TDD**：新增 `tests/test_settings_slot_config_route.py` 11 例（保存路由、per-slot
   键不污染主配置、初值路由、恢复默认只碰 slot 文件、reload-merge 并发纪律、主身份/
   legacy/非 slot 身份不分流、键集单一来源、harness 置灰摘除）；4 个既有文件的置灰
   用例改为「可编辑 + 值落主配置」的契约（`test_music_player_settings.py` 3 例、
   `test_quiet_mode.py`、`test_weather_settings.py`、`test_settings_network.py` 2 例）。
   三组消融（撤分流 / 撤恢复默认闸 / 撤落盘前重读）各自令对应用例变红，先红后绿证据
   在案。
3. **布局与可访问性**：无新增控件、无新增 QSS、无行序变化；摘除置灰只影响
   `setEnabled` 与 tooltip（子宠页这些行现在与主宠页同态）。
4. **跨平台**：产品代码无新平台分支（路由只判拓扑与身份）；真实 GUI 验收仅本机
   Windows（离屏平台 + 真实控件与真实配置文件断言），macOS / Linux 未跑（不推断）。
5. **视觉与文档**：本记录即变更记录；`mark_main_pet_only` 的删除与仍在置灰的两处
   已在上表登记。

### 2026-10-08 — 右键菜单模板键退役（`context_menu_template`，唯一设置项删除）

旧版扁平右键菜单全量退役 ⇒ 唯一在设置页表达它的持久设置 `context_menu_template`
（行键 `menu_template`，标题「菜单版本（新版 / 旧版）」）失去唯一消费者，整键删除。
这是本文适用范围里的**删除持久设置 + 删除设置行**，逐项记录。

| 项 | 本刀口径 |
|---|---|
| 准入复核 | 删除不新增准入；被删项本身也不再满足准入第 5 条（产品无法可靠自动推断已被"只剩一套菜单"的事实取代） |
| 键与去向 | `context_menu_template` 从 `Config._initial_data()`、reload 白名单、`_normalize_pet_settings()`、设置页控件与保存回写、默认值标记表、搜索别名表一处不剩。**旧 key 有明确去向**：`Config._migrate_menu_template_config()` 在读盘路径读旧值 → 记一次 info → 丢弃（同 `decode_broker_enabled` 先例），不报错、不回退、不写回；主配置与每个 slot 配置走同一条构造路径 |
| 旧入口去向 | 菜单里的「切换到新版菜单 / 切换回旧版菜单」项随旧版菜单删除（`add_template_switch` 无消费者）；「AI 设置」按 Q6/Q7 既定决定保持并入「桌宠设置 → AI 与对话」，不复活独立快捷入口 |
| 搜索别名 | 「菜单模式」→ `menu_template` 的别名删除：该行已不存在，别名留着只会空转。搜「菜单模式 / 旧版菜单 / 切换菜单」自此 0 候选（不是没搜到） |
| 恢复路径 | 无需恢复：菜单恒为现代树，无失败分支；设置页其余行不受影响 |
| 平台 | 无平台分支（该键与平台无关） |
| 不适用 | 新增设置项、披露层级、capability matrix、预览——本刀没有对应改动 |

准出对应：

1. **契约**：键/默认值/归属/依赖变更见上表；旧 key、旧入口、旧搜索别名逐条有去向（本文「准出」第 1 条）。
2. **TDD**：`tests/test_config_schema.py` 新增 4 例（主配置静默丢弃 + 不写回 + slot 配置丢弃 + 磁盘上键消失），
   先红后绿；`tests/test_menu_layout.py` 把"切到旧版并落盘"的旧用例改为"设置页不再有菜单版本控件、
   保存不再写回该键"；`tests/test_architecture.py` 增加"退役键只许出现在迁移函数里"的守卫
   （实现前它准确指向 `modern_settings_dialog.py:916/2367` 与 `settings_default_marks.py:89` 三处残留）。
3. **布局与可访问性**：删除一行（含其下拉）后「菜单」域仍只有「内容与布局」一组，行序与
   搜索索引、默认值标记覆盖率快照同步更新；无新增控件、无新 QSS。
4. **跨平台**：无平台分支；真实 GUI 验收仅本机 Windows（截图为程序化断言替代，见 PR 报告）。
5. **视觉与文档**：本记录即变更记录；README 的三处「一键回到旧版」表述已更正；
   Q6/Q7 规划书的迁移条目已勾掉；`CONTEXT.md` 未提及菜单模板键，无需更新。

### 2026-10-08 — 设置页第三刀：默认值呈现 + 单项重置（纯呈现层）

本刀**不新增、不改动、不移除任何设置项**：配置键、默认值、归属、依赖与保存语义零改动，
因此「准入」6 条不需要重新逐条论证；改的是设置页交互（本文适用范围里的「修改设置页布局、
保存语义」），按「准出」逐项记录。设计口径：`.scratch/SETTINGS-UI-DESIGN-K3-20261007.md`
§五第三刀（≤ +150 行）。

| 项 | 本刀口径 |
|---|---|
| 判定 | 行当前值 ≠ `Config` 出厂默认 → 该行进入「已修改」态（标记 + 默认值小字 + 重置入口）；默认态三者全不呈现 |
| 默认值来源 | `Config._initial_data()`（唯一真相源）。新增 `pet/settings_default_marks.py` 只登记「行 → 配置键路径」，**一个默认值都不写**；对账用例见 `tests/test_settings_default_marks.py` |
| 覆盖 | 四类控件（ToggleSwitch / ModernSelect / BrowserSpinBox / QLineEdit）共 136 行中的 120 行有可比默认值；其余 16 行（AI 服务商逐条目字段、`island_metrics` 列表成员、台词编辑层记忆）没有单一默认值 ⇒ 不显示标记，清单钉在测试快照 `NO_DEFAULT_ROWS` |
| 单项重置 | 只把控件值设回默认；落盘时机跟着**该行自己的保存语义**走——即时生效型开关（`click_sound_enabled` / `agent_link.sound_enabled`，控件 `toggled` 已直连宿主的 `_apply_*_enabled_now`）改一下就写盘，其余行随设置窗关闭的既有 `_write_config` 写回（`closeEvent` / Esc 也写）；本刀不新增写回路径、不绕过保存流；不弹确认框（代价低、可再改回）。全量「恢复默认设置…」流程未动 |
| 禁改项 | 子宠页的进程级 / `mark_main_pet_only` 行照旧置灰，且不给重置入口；依赖隐藏行不显示标记（可见性由 Qt 传播，不做额外记账） |
| 不做 | 四类之外的控件（QDoubleSpinBox / QComboBox / 颜色与路径选择器 / 复合控件）整行不参与，既不显示标记也不报错；未纳入的行等于「没有可比默认值」，不视为漏改 |
| 不适用 | 新增设置项、迁移、平台 capability matrix、披露层级——本刀没有对应改动 |

准出对应：

1. **契约**：无键/默认值/归属/依赖变更；失败路径不涉及（标记只是呈现，重置仍受既有保存与校验约束）。
2. **TDD**：新增 `tests/test_settings_default_marks.py` 13 例（默认态无标记、三类控件 + QLineEdit 的标记与默认值文本、单项重置不写盘、保存 round trip、子宠页禁改项、依赖隐藏行、无默认值行不报错、覆盖率快照、布局与可访问性、无 chat 打包变体、映射表只登记路径、默认值来源护栏）；关闭本功能的消融实验下 10/13 变红（剩下 3 例是表结构与默认值来源的护栏，不依赖接线）。
3. **布局与可访问性**：三档宽度（720 / 900 / 1200）+ 真实 Windows GUI（`windows` 平台插件、SF Pro Text 13px）实测——标记与重置按钮都在行内、不与控件重叠、行高按新增一行文本增高；重置按钮有 `accessibleName`（含行标题）与键盘焦点。明暗主题复用既有 `settingHint` / `QPushButton` 令牌，无新增 QSS 面。
4. **跨平台**：无平台分支（四类控件的判定与 `Config` 默认值跨平台同源）；真实 GUI 验收仅本机 Windows，macOS / Linux 未跑（不推断）。
5. **视觉与文档**：本记录即变更记录；代表截图未产出（本会话无图像复核手段，改用程序化几何断言 + 真实 GUI 实测数字，见第 3 条）；未改 Shared UX Contract / Settings System / Menu Action Model，`CONTEXT.md` 无需更新。

补记（终审修复批，同日）：本刀有两处表述与现实不符，按现实更正，行为零改动——① 单项重置的落盘时机改为如实表述（见上表「单项重置」行）：即时生效型开关重置后立即写盘，其余随设置窗关闭写回；`pet/settings_widgets.py` 的按钮 tooltip 与 `pet/settings_default_marks.py` 的模块 docstring 同步更正。② macOS 专属行「显示 Dock 图标」原缺默认值映射（行键 `dock_icon` ≠ 配置键 `show_dock_icon`）：macOS 上该行既不出「已修改」标记也不能改回默认，且覆盖率快照必红；映射已补，并加了一条 darwin 模拟下的快照用例（`tests/test_settings_default_marks.py::test_macos_only_rows_align_with_the_same_snapshot`）。

### 2026-10-08 — 设置页第四刀：搜索增强（折叠组标题 + 口语别名入索引，纯呈现层）

本刀**不新增、不改动、不移除任何设置项**：配置键、默认值、归属、依赖与保存语义零改动；
改的是设置页搜索的候选集装配（本文适用范围里的「修改设置页布局、保存语义」中的交互面），
按「准出」逐项记录。设计口径：第一刀遗留（搜「启动项」0 命中）+ `.scratch/SETTINGS-UI-DESIGN-K3-20261007.md` §五第四刀。

| 项 | 本刀口径 |
|---|---|
| 折叠组标题入索引 | 只认可折叠组（`SettingsSection(advanced=True)` 与 `CollapsibleGroup`）；普通小标题不入（本就在首屏可见，纳入只会灌水）。命中组标题 = 该组**全部行**入候选，展开/切标签沿用既有祖先链机制 |
| 口语别名 | 人工策展小表（`pet/settings_search.py::ROW_ALIASES`，7 条），每条有「真实用户会这么说」的理由；命中方向只认「别名 ⊂ 查询」。已考察并有意不收：穿透/唱歌/歌词/背景/提示音（关键词已覆盖，加了空转）、恢复默认（落点是侧栏按钮不是设置行，测试钉住 0 命中防误判） |
| 次序与去重 | 关键词 → 组标题 → 别名，跨源去重保序；关键词永远排最前 ⇒ 既有首次命中/域跳转/页内标签切换与改动前逐位一致（9 个查询实测首命中全同） |
| 依赖语义 | 依赖隐藏行「不改配置只给说明」的语义不变（「网络延迟检测」命中仍给「需先开启」说明，实测） |
| 不做 | 拼音/分词引擎、新依赖、候选集纳入非 SettingRow 元素（侧栏按钮等） |

准出对应：

1. **契约**：无键/默认值/归属/依赖变更；本模块不读配置（只读行文案与控件归属）。
2. **TDD**：新增 `tests/test_settings_search_aliases.py` 13 例（组标题命中高级组/折叠框、口语别名、去重计数、无义词回归、既有搜索回归含回车遍历、no-chat 变体、缓存语义）；消融（撤模块+还原内联）下 11/13 变红，先红后绿证据在案。
3. **布局与可访问性**：候选集装配不改变任何行的呈现；状态行/计数语义不变。
4. **跨平台**：无平台分支；真实 GUI 验收仅本机 Windows，macOS / Linux 未跑（不推断）。
5. **视觉与文档**：本记录即变更记录；搜索性能净增约 1.0 ms/击键（memo 后 1.73 ms/次，221 行，实测）；`CONTEXT.md` 无需更新。

### 2026-10-08 — 设置页第五刀：按区直找（恢复子分区 + 页内跳转条 + 组描述 + 视觉层级，纯呈现层）

本刀**不新增、不改动、不移除任何设置项**：配置键、默认值、归属、依赖与保存语义零改动，
**行键一个都没动**；改的是设置页的布局、分组呈现与行措辞（本文适用范围里的「修改设置页
布局」）。分支 `feature/settings-ux-polish`，三个提交各自独立可回滚。

| 项 | 本刀口径 |
|---|---|
| 恢复被压平的子分区 | 域装配原先把旧页的行用 `findChildren` 整表捞出来塞进单张卡片，旧页的子分区就此消失。主动识屏 15 行拆回 4 组（开关与节奏 2 / 什么时候看 4 / 看哪些软件 3 / 细调（高级）6）、语音报时 12 行拆 3 组（何时报 3 / 用什么声音 4 / 说什么 5）、节日提醒 12 行拆 3 组（开关 5 / 时间 3 / 文案 4）；组名带页名前缀。行键、行序与域归属一字未改，只换容器 |
| 自动化与联动重排 | 顶层顺序 = `page_content` 装配表顺序：待办提醒 → 免打扰 → 主动识屏四组 → 消费统计 → Agent 联动（折叠）→ 文案风格与模板 → 自定义台词（折叠）。删掉 `insertWidget(0/1)` 倒插逻辑；`page_content` 最小扩展为可接收已构造好的 QWidget（折叠框） |
| 桌面胶囊 | 「桌面胶囊（灵动岛）」的压平是 2026-09-17 定稿口径，本刀**不动**（只有探测间隔另立高级组） |
| 页内跳转条 | 页头标题下一排 chip（`QPushButton#settingsPageAnchor`），一格一个可见分区；当前页 / 当前标签 ≥4 个区才显示（实测：AI 与对话 7、自动化与联动 10、语音 6、桌宠·动作与碰撞 6 出现；常规 / 互动 / 菜单 / 桌面组件 / 文件识别 / 更新 不出现）。点击把该区**顶到视口上沿**（留 8px，不用 `ensureWidgetVisible`——长卡片里它等于没跳）；目标是高级组或折叠框时先展开再滚（口径同搜索命中）。整组被前置开关隐藏时 chip 同步隐藏；页内标签切换时按当前标签重建（`SettingsTabContainer` 新增 `currentKeyChanged` 信号） |
| 组描述 | `SettingsSection` / `CollapsibleGroup` 新增 `description` 与 `set_description()`：组标题下一句人话（`QLabel#sectionDescription`，12px），**高级组收起时也显示**。文案表 `SECTION_GUIDE` 覆盖全部 49 个可见组；「更新」域是命令/状态面板，没有任何分区，故无描述 |
| 行标题重写 | 14 行只改措辞、行键不动（如「质量倍率」→「体重倍率」、「dry-run 验证模式」→「试运行（只记日志、不花钱）」）；旧说法补进 `settings_search.ROW_ALIASES`（+12 条，表内共 19 条），老用户仍搜得到 |
| 视觉层级 | `QLabel#sectionTitle` 13px→15px/600、上方留 6px；新增 `#sectionDescription` 12px（浅 `#8a8d93` / 深 `#8e8e97`）；`QPushButton#settingsTaskTab` min-height 26→32、padding 0 16px、13px；新增 chip 样式（圆角 12、浅底、hover/focus 2px 蓝描边）。明暗两套 QSS 同步 |
| 不做 | 侧栏 10 域与 `SETTINGS_DOMAIN_NAV` 未动；搜索候选集装配未动；右键菜单里的「dry-run 验证模式」动作文案未动（那是菜单面，另有自己的测试契约） |
| 不适用 | 新增设置项、配置迁移、平台 capability matrix、披露层级——本刀没有对应改动 |

准出对应：

1. **契约**：无键 / 默认值 / 归属 / 依赖变更。行键与域归属是外部契约，逐条由
   `tests/test_settings_page_guide.py` 钉住（拆组前后 15 / 12 / 12 行一个不漏，且没有任何行掉进
   「待分类（开发期）」）。失败路径不涉及：本刀不做写入。
2. **TDD**：新增 `tests/test_settings_page_guide.py` 20 例（布局顺序辅助函数、三处拆组、自动化页顶层顺序、
   跳转条生成/门槛/顶对齐跳转/展开后再滚/跟随隐藏/标签切换重建、720×500 不越界不裁切、
   描述覆盖率守卫、字典无过期键、描述过黑话判据、高级组收起时描述可见、14 行定稿措辞、旧词可搜）。
   消融实验：撤掉批 1 的产品改动 3 例变红；撤掉批 2 的 `install(self)` 接线 9 例变红（20 例中），
   先红后绿在案。
3. **布局与可访问性**：720×500 最小窗口下 chip 不越界（超宽自动换行，实测两行）、组描述不纵向裁切；
   chip 可 Tab 聚焦，accessibleName 为「跳到「X」分区」；主文件行数预算按实测从 2495 校准到 2497
   （只在装配处加了 import 与 `install(self)` 接线，主体全在新模块）。
4. **跨平台**：产品代码无新平台分支（分区遍历、跳转条、描述是同一条 Qt 代码路径），但
   **测试按平台条件分叉**：主动识屏整页与 foobar / 浏览器媒体两行只在 Windows 构造
   （`settings_pet_controls` 的平台闸门），依赖它们的用例改为「按被测对话框实际构造结果
   驱动」（有则验、无则跳过或换一个三平台都有的等效目标），组描述覆盖率与「无过期键」守卫
   只对本平台实际存在的组校验。Ubuntu / macOS 会碰到的平台差异已在
   `sys.platform = "linux"` 的模拟构造（`import pet` 前打补丁，跑真实
   `ModernSettingsDialog`）与同一补丁下的聚焦 pytest 里逐条跑过；真实 GUI 验收仅本机 Windows
   ——`windows` 平台插件实测 sectionTitle 15px/600、sectionDescription 12px `#8a8d93`、任务标签高 34px、
   chip 84×28 且实际渲染底色 `#f0f1f3`（证明 QSS 令牌生效）；macOS 真实机未跑（不推断）。
5. **视觉与文档**：本记录即变更记录；代表性截图在 `.scratch/settings-ux-polish/`（本刀为呈现层改动，
   截图仅供人工复核，未做像素级比对）；未改 Shared UX Contract / Settings System / Menu Action Model，
   `CONTEXT.md` 无需更新。

### 2026-10-17 — 每日一签（PR #290）归位「互动 · 抽签」+ 4 个新键登记

本刀**新增 4 个持久键**（3 个开关 + 1 个运行时状态）与**行归属（IA）**的变更：作者提交
（`1dc37ed2`）曾新增一个只有一组的**一级域「趣味」**（能力域 10 → 11）并为此把侧栏
布局间距 3→0、导航行距 1→0；本轮按本文准入判**不合格**并撤回。签库 48 支、取签确定性、
状态口径、语音播报一条未改。

| 项 | 本刀口径 |
|---|---|
| 新增键 | `divination_enabled`（默认 **开**）/ `divination_speak`（默认关）/ `divination_hint`（默认开）与运行时状态 `divination_state`（默认 `{}`；`{date, quote_id, drawn[≤48], hint_date}`）。**都是全新键**：老配置没有它们 → 取默认；出厂默认与「恢复全局默认」共用 `Config._initial_data()`，没有第二份真值。`divination_state` **没有设置行**——它是状态不是偏好，设置页不读也不写它 |
| 三个开关为什么是**进程级**键 | 签是一天一支的进程级状态（不逐宠）：三个键都不在 `PER_SLOT_SETTING_KEYS`，子宠页改它们由设置进程的配置路由直写主配置（`settings_slot_config`），因此**不置灰**。由 `tests/test_settings_slot_config_route.py` 的 `main_only` 清单与"子宠页保存落主配置"用例钉住 |
| 准入复核（新一级域不合格的三条理由） | ① 本文「准入记录」末段：新增一级能力域须"代表长期独立用户目标、预计包含**至少两个**稳定设置组"——【趣味】只有一个组、四行；② 同一能力域内的**同级任务**适合页内标签（既有先例：菜单域的 菜单编排/快捷启动/外观；互动域的 点击与音效/自言自语/天气）；③ 代价不对称——为在默认 800×560 里多塞第 11 个域，作者把侧栏布局间距与导航行距压到 0，**所有域**的点击目标与呼吸空间一起缩水 |
| 归位落点 | 「互动」域 → 第四个页内标签「抽签」（`settings_interaction.TAB_KEYS/TAB_LABELS` 追加 `("divination","抽签")`）。判据是代码事实：抽签与「天气」同族——"用户主动拉一次、桌宠给一个结果"的互动面；且它的每日提示本来就挂在"点桌宠"这条交互路径上（`divination_hint_on_interaction`）。行与控件仍由 `pet/settings_divination.py` 构建（与 `settings_weather` 同口径），对话框只留一行保存委托 |
| 侧栏间距撤回 | `modern_settings_dialog`：布局间距 **0→3**、导航行距 **0→1**；`settings_widgets.SETTINGS_DOMAIN_NAV` 删掉 `("趣味","play")`（回到 10 个域）；`SIDEBAR_ROW_HEIGHT` 上方那段"要从间距里挤"的注释随之删除。本机实测：800×560 下侧栏余量 **17px**、720×560 同样全落在视口内（探针 `.scratch/divination-pr290/probe_settings_layout.py`，真实 `windows` 插件） |
| 文案去向 | 总开关关掉时那句去处提示 `设置 → 趣味 里打开` → `设置 → 互动 · 抽签 里打开`（用户照着去找，指向已不存在的域就是误导）；`config.py` / `settings_page_guide.py` 里同处注释一并归位；「试听今天的签」行说明里的 Markdown 星号 `**不改签号**` 去掉（Qt 里就是两个字形星号） |
| 搜索 / 默认标记 | 三行行键与顶层配置键同名 → 走 `settings_default_marks` 的"同名回落"路径，进「已修改」标记覆盖面（按钮行「试听」不参与）；搜「抽签」「每日一签」「试听今天的签」都命中，且**自动切到抽签标签**（否则结果在视野外）。两组都有用例 |
| 旁路预合成（与设置无关但同 PR 的通道语义） | `VoiceChimeService.precache()` 的预合成角色与**报时预合成**分家：新增 `AUX_PRECACHE_ROLE`，旁路**不碰**报时那一组 `_precache_slot/_text/_bubble/_path` 占位。理由：两者原共用 `role="precache"`，旁路**失败**会清掉报时**已合好**的占位（到点白等一次冷合成）、**成功**会把 `_precache_path` 覆盖成旁路的 mp3。消融：换回旧实现时本轮 3 条新用例全红 |
| 不做 | 不改签库/取签算法/档位权重/状态形状；不动右键菜单段位与模板；不动「互动」域既有三个标签；不新增任何"预合成管理"通用框架（只要一个角色常量与三处分支） |
| 不适用 | capability matrix（签与平台无关，产品代码无新平台分支）；披露层级（三行都在 primary，无 expert 参数） |

准出对应：

1. **契约**：键、默认值、归属、依赖、保存时机（随设置窗关闭的既有写回，不新增路径）、
   迁移（4 个全新键，无旧键/旧入口/旧别名需要去向）逐条见上表；行键与域归属是外部契约，
   由 `tests/test_menu_layout.py` / `test_settings_pet_tabs.py` / `test_settings_interaction_tabs.py`
   / `test_desktop_pet_features.py` 四处按**实际构造**断言（10 域 + 四标签）。失败路径不新增：
   总开关关掉时点击给一句去处提示且**不写状态**（用例 + 实机各一条）。
2. **TDD**：本轮新增/改造 7 个测试文件（净 +249 / −14）。先红的证据：把
   `pet/voice_chime_service.py` 换回 `HEAD` 版本后，旁路预合成的 3 条新用例**全部失败**
   （两条参数化 + 一条完成路径），恢复后全绿；IA 归位侧的四条新用例在改动前一条都不成立
   （没有「抽签」标签、侧栏间距是 0）。
3. **布局与可访问性**：真实 `windows` 平台插件（非 offscreen）下六档实测——
   800×560 / 720×560 × 明暗两档 + 800×560 @1.5 倍字体：10 个域全部落在侧栏视口内并逐个
   可选中切页、抽签四行不横向裁切、说明文字按 `heightForWidth` 不纵向裁切、滚到底最后一行
   可见（探针脚本见 `.scratch/divination-pr290/probe_settings_layout.py`，六档全过）。
   截图四档（项目自带 `scripts/capture_settings_pages.py --interaction-details`：
   `03-互动-抽签.png` 等）逐张人工复核；1.5 倍字体下窗口最小高度被自身撑到 746px
   （该档不受 800×560 约束），布局同样无裁切。
4. **跨平台**：产品代码无新平台分支（判据是标准库与 Qt 通用控件）；真实 GUI 验收仅本机
   Windows，macOS / Linux 未跑（不推断）。
5. **视觉与文档**：本记录即变更记录；交付证据见
   [`PR-REPORT-DIVINATION-2026-10-17.md`](PR-REPORT-DIVINATION-2026-10-17.md)（逐文件说明 /
   离线性能实测 / 实机运行记录）并在 [`INDEX.md`](INDEX.md) 的「PR 报告存档」登记。
   `CONTEXT.md` 无新概念需要登记（「每日一签」的口径写在 `pet/divination.py` 的模块
   docstring 与设置页文案里）。

### 2026-10-29 — petcore：重置设置入口移植（命令类，无新增设置项）

本刀**不新增、不删除任何持久设置**：没有新键、没有默认值变更、没有迁移；改的是设置页的
命令入口与保存语义。证据见
[`PR-REPORT-PETCORE-NETWORK-MUSIC-RESET-TTS-2026-10-29.md`](PR-REPORT-PETCORE-NETWORK-MUSIC-RESET-TTS-2026-10-29.md)。

| 项 | petcore 口径 |
|---|---|
| 准入判断 | 重置是**命令不是偏好**（本文准入规则第 1 条的反例：一次性动作、没有持久值），所以不进设置条目、不加配置键；沿用 2026-10-17 的既有结论——侧栏命令类控件**不进搜索索引**，落点在侧栏底部 |
| 作用域 | petcore 与主分支存储布局不同：主宠的全局键与本宠键同在 `config.json`，子宠本宠键在 `config-pet-N.json`。因此两个按钮是**两组键**（`GLOBAL_CONFIG_KEYS` ∩ `DEFAULTS` vs `DEFAULTS − GLOBAL_CONFIG_KEYS`），不是两个文件；主宠页两个按钮各管一半，谁都不覆盖谁 |
| 保留项 | `active_pets`、`positions` 任何作用域都不重置；「重置本宠」另保 `character`/`rx`/`ry`/`screen_name`（身份与位置是这只宠的存在本身，同主分支 `reset_slot_profile` 口径）；未登记键（`extra`）不动 |
| 不碰的东西 | `api.json`（服务规格）、系统钥匙串（API Key）、开机自启（petcore 是纯注册表状态，没有配置键）——确认框正文逐条写明 |
| 确认框 | `QMessageBox.Warning`，「重置」是 DestructiveRole、**默认键与 Esc 都落「取消」**；两个作用域两套文案，按钮标签自己写作用域（不靠 tooltip 猜） |
| 关闭语义 | 重置已落盘 → **直接 `done(Accepted)`**，跳过 `_commit()` 与 `reject()` 的快照回滚。petcore 的 X 关闭=保存、取消=回滚快照，任何一个都会把旧控件值写回去（=重置白做） |
| 失败路径 | 写盘失败 `reset()` 回滚内存并弹「无法写入配置：…」，窗口不关；全局作用域额外 `pets.sync_shared_settings()` + `reload_menu()`，二者失败只记 warning、不掩盖重置结果 |

准出对应：契约（无新键 / 无迁移 / 失败路径明确）✓；TDD（`tests/test_petcore_settings_reset.py`
8 例 + `tests/test_petcore_settings.py` 6 例，先红后绿）✓；布局（720×500 最小窗口 × 13/18px
两种字号下两枚按钮都落在侧栏视口内且可见、导航仍有高度——**几何断言有，真机截图未做**）；
跨平台（纯 Qt 文案与键级操作，无平台分支）✓；文档（本节 + L124 + PR 报告 + `INDEX.md` 登记）✓。

### 2026-10-31 — petcore 反馈批次 2：音频设备 / 直播色键 / ASR 实时 / 自语每日

本刀新增 10 个持久键，均为**有稳定默认值的偏好**（诊断/一次性命令不进设置）。
逐键准入与迁移见下表；设置落点、搜索别名与保存语义见各行。

| 键 | 默认 | 作用域 | 披露 | 依赖 / 失败路径 | 搜索别名 |
|---|---|---|---|---|---|
| `music_audio_device` | `""` | 全局 | primary | 空=跟随系统默认；手选端点拔掉时 runtime 回退默认并记一条 warning，不写配置 | 音频输出 / 输出设备 / 耳机 |
| `music_audio_device_name` | `""` | 全局 | primary | 仅 UI 回显；端点 id 仍在 `music_audio_device`，名字不参与采样 | 输出设备 |
| `asr_device_name` | `""` | 本宠 | primary | 仅 UI 回显；`asr_device` 已有整数索引 | 麦克风 |
| `asr_stream_enabled` | `True` | 本宠 | primary | 关闭后不产生 partial，停止后仍做一次完整识别 | 实时 / 预览 / 字幕 |
| `asr_partial_interval_ms` | `800` | 本宠 | advanced | 400–3000；sapi 实际钳到 ≥1500ms，避免短进程排队 | 刷新间隔 |
| `stream_capture_keycolor` | `False` | 全局 | primary | 为真时 normalize 强制 `stream_capture_mode=True`；关模式必须先关本键（否则被强制翻回） | 色键 / 绿幕 / OBS / 直播 |
| `stream_key_color` | `#00FF00` | 全局 | primary | 只接受 `#RRGGBB`，非法值归一为默认；空/坏值不阻止启动 | 色键颜色 / 绿幕 |
| `self_talk_daily_enabled` | `True` | 本宠 | primary | 每日句失败回退普通候选；状态文件坏/缺失按未说处理 | 每日一句 / 今日台词 |
| `self_talk_daily_texts` | 12 句 | 本宠 | primary | 每行一条；空池回退 `self_talk_texts`，不阻断自语 | 每日台词池 |
| `self_talk_daily_sequence` | `False` | 本宠 | advanced | 为真时按 `\|`/换行/句号拆段走 `say_sequence`；显示失败不标记已说 | 连说 / 多气泡 |

**迁移 / 兼容**

- 全部为**新增键**：老配置没有它们 → 取默认；没有旧键/旧入口/旧别名需要去向。
- `stream_capture_mode` 仍是布尔键（老值原样可用）；`stream_capture_keycolor` 只叠加模式，
  关闭时先清 keycolor 再清 mode，避免 normalize 的强制关系把「关闭」翻回 true。
- 音频/ASR 设备名只用于回显，拔设备/换设备不会写脏配置。

**准出对应**

1. **契约**：上述键、默认、作用域、依赖与失败路径；直播/音频/ASR 均实时作用到宿主，
   取消/关闭按设置窗快照回滚（`AppearancePage.discard_changes` 已含三键）。
2. **TDD**：`test_petcore_music_audio_device.py`、`test_petcore_music_mod.py`、
   `test_petcore_capture_probe.py`、`test_petcore_stream_mode.py`、
   `test_petcore_settings_voice.py`、`test_petcore_settings.py`、
   `test_petcore_self_talk_daily.py` 覆盖默认、round-trip、取消回滚、坏值归一与设备回退。
3. **布局/可访问性**：新行都在既有 `SettingsCard.add_row` / `expand=True` 口径内，
   标签与可访问名可搜索；窄窗不新增横向固定宽度（设备下拉 220px，自检按钮可换行）。
4. **跨平台**：音频端点/直播读回仅 Windows；非 Windows 分别返回空端点/`supported=false`，
   设置行保留并说明原因（不创建伪控件）。
5. **文档/视觉**：本记录 + L141 + PR 报告 + `INDEX.md` 登记；直播三选一与色键颜色
   在真机 1100×800 / 720×500 由设置页几何测试覆盖，OBS 真机截图未做（见报告）。

### 2026-10-31 — petcore 反馈批次 3：音频输出 / 每日池 / 分段下载 / 互通与人格记忆

本刀新增/变更的持久键。`im_qq_*` 是 mod 的 `config.extra` 键（无 DEFAULTS 类型，值上限
4KB/总量 64KB）；其余进 core `DEFAULTS`，全局键同时进 `GLOBAL_CONFIG_KEYS`。

| 键 | 默认 | 作用域 | 披露 | 依赖 / 失败路径 | 搜索别名 |
|---|---|---|---|---|---|
| `audio_output_device` | `""` | 全局 | primary | 空=跟随系统默认；手动设备不存在时静音且不回退（`AudioRoute.mode=missing`），配置不写脏；无 QtMultimedia=unavailable | 音频输出 / 输出设备 / 耳机 / 外放 |
| `audio_output_device_name` | `""` | 全局 | primary | 仅回显；设备 id 在上一键，名字不参与路由 | 输出设备 |
| `self_talk_daily_count` | `12` | 本宠 | primary | 1–24；当天抽完回退普通自语 | 每天几句 / 每日一句 |
| `self_talk_daily_texts` | `[]`（原 12 句） | 本宠 | primary | **默认语义变更**：空=随包 1200 句池；旧默认 12 句在 normalize 识别为「未自定义」→ `[]`；用户改过任一句则保留自定义 | 每日台词 / 自定义台词 |
| `market_download_connections` | `4` | 全局 | advanced | 1–8；1=旧单流；分段失败自动回退单流一次 | 下载连接数 / 分段下载 |
| `market_download_sources` | `"auto"` | 全局 | advanced | `auto|ordered|race`；多源时竞速，单源不额外探测 | 下载源 / 镜像 |
| `ai_web_search_engines` | `["baidu","duckduckgo"]` | 全局 | primary | 多引擎扇出 + URL 去重；空=只用 `ai_web_engine`；单引擎失败继续下一个 | 多引擎 / 搜索引擎 / 联网 |
| `ai_web_search_max_sources` | `4` | 全局 | advanced | 1–8；合并后交给模型的最多来源数 | 来源数 / 引用 |
| `ai_web_search_page_chars` | `12000` | 全局 | advanced | 2000–40000；读页正文上限，越大越慢 | 正文上限 / 网页正文 |
| `chat_dsh_mode` | `False` | 全局 | primary | 聊天窗的 DSH 模式：开=侧栏出现「DSH 对话」分组 + 共享 SSE 常驻（审批在 AI 视图也收得到）；关=分组隐藏、当前会话回落最近 AI 对话 | DSH 模式 / DSH 分组 / 侧栏 |
| `chat_dark_mode` | `False` | 全局 | primary | 只影响对话窗（侧栏/标题/消息/输入区/DSH 视图）；标题栏月亮按钮与设置页是同一个开关；无持久化失败路径（保存失败只记日志，界面保持当前态） | 深色 / 夜间 / 暗色 / 主题 / 对话窗外观 |
| `dsh_memory_inject` | `True` | 全局 | primary | 为真时 DSH prompt 带 `context.memory`（内部 system，不进历史） | DSH 记忆 / 互通 |
| `ai_memory_share_channels` | `True` | 全局 | primary | AI 的 `pet` 与 DSH 的 `dsh` 主人私聊通道互见；关=退回严格 scope（只 `shared` 跨通道）；QQ 始终隔离 | 共享记忆 / 跨通道 / 记忆可见性 |
| `ai_memory_import_dsh` | `True` | 全局 | primary | 只读全部外部记忆源：`<data_root>/memory/facts.jsonl`（dsh.memory）、`<workspace>/.dsh-meow/memory.db`（meow-memory）、身份接力 `facts.jsonl`、feiyu `sessions/<sid>/log.jsonl`；关=不新增镜像，已有保留；源缺失只显示「未找到」 | 外部记忆同步 / dsh.memory / meow-memory / 身份接力 / feiyu |
| `ai_memory_identity_dir` | `""` | 全局 | advanced | 空=`~/.dsh/identity-memory`；只读其中的 `facts.jsonl`，不写回；坏行只标「部分读取」，不删除已有镜像 | 身份接力 / identity memory / 只读 |
| `ai_memory_feiyu_root` | `""` | 全局 | advanced | 空=先读 `~/.dsh/feiyu-memory-root.json` 的 `root`，再退回 `~/.dsh/feiyu-memory`；只读 `log.jsonl`，不写回 | feiyu 记忆 / 叙事 / 日结 / 只读 |
| `ai_memory_feiyu_session` | `"__default__"` | 全局 | advanced | 读取哪个 feiyu 会话日志；空值归一化为 `__default__`，与 feiyu 的 sharedMemory 默认库一致 | feiyu 会话 / session |
| `dsh_persona_inject` | `True` | 全局 | advanced | 预留给人设注入；当前 DSH 只注入记忆，人设仍由 DSH preset 决定 | DSH 人设 |
| `dsh_history_limit` | `200` | 全局 | advanced | 20–500；DSH 历史回放条数上限 | DSH 历史 |
| `im_qq_enabled` | `False`（extra） | 全局 | primary | 默认关；缺 webhook/凭据端口时只通知不启动 | QQ / OneBot |
| `im_qq_api_base` | `""`（extra） | 全局 | primary | 空=只监听不发送；非法地址发送失败会冒泡 | OneBot API |
| `im_qq_webhook_port` | `8790`（extra） | 全局 | advanced | 1024–65535；端口占用启动失败可见 | webhook / 端口 |
| `im_qq_webhook_path` | `/onebot`（extra） | 全局 | advanced | 必须与网关 POST 路径一致 | webhook |
| `im_qq_reply_mode` | `"notify"`（extra） | 全局 | primary | `off|notify|ai`；`dsh` 自动回复留待下一版 | 自动回复 / 回复模式 |
| `im_qq_notify_bubble` | `True`（extra） | 全局 | primary | 收到消息冒气泡；群聊只显示前 120 字 | 气泡 / 通知 |
| `im_qq_allowed_groups` | `[]`（extra） | 全局 | primary | 空=忽略所有群消息；非空按群号白名单 | 群白名单 |
| `im_qq_allowed_users` | `[]`（extra） | 全局 | primary | 空=忽略所有私聊 | 私聊白名单 |

**凭据**：`im.qq/access_token`、`im.qq/webhook_token` 只进钥匙串；`config.json`/`api.json`
不出现。webhook token 首次启动自动生成，设置页只显示「自动生成」。

**迁移 / 兼容**

- `self_talk_daily_texts` 的默认值从 12 句改成 `[]`：旧配置里的**原样 12 句**被 normalize
  识别为 `[]`；用户真编辑过的列表保留。没有新增迁移标记文件，因为这是值级幂等判断。
- 会话 schema 1→2 的迁移不属于「设置键」，见 L146 与 `docs/INTEROP-ARCHITECTURE.md`。
- `audio_output_device` 与 `music_audio_device` 是两个键：前者控制桌宠发声，后者只控制
  音乐识别采样设备；设置页 hint 已写明。

**准出对应**

1. **契约**：上表键、默认、作用域、失败路径；音频路由实时扇出到所有宠物窗 + AudioAdapter；
   分段下载配置实时被下一次安装读取；DSH/QQ 设置页保存/取消按各自页面语义。
2. **TDD**：`test_petcore_audio_output.py`、`test_petcore_self_talk_daily.py`、
   `test_petcore_net_ranged*.py`、`test_petcore_market_download_segmented.py`、
   `test_petcore_interop_memory.py`、`test_petcore_memory_service.py`、`test_petcore_dsh.py`、
   `test_petcore_webhook.py`、`test_petcore_qq_mod.py`、`test_petcore_websearch.py` 覆盖默认、
   round-trip、取消回滚、坏值归一、缺失设备静音、200 回退单流、审批 410、去重与白名单。
3. **布局/可访问性**：音频输出行在「语音」顶部，设备下拉 + 刷新按钮 + 状态行；
   每日池预览是编号列表 + 句数 + 明天再看 + 折叠自定义；QQ 设置页各行均 `expand=True`，
   搜索别名覆盖 QQ/OneBot/群白名单/私聊白名单/令牌。
4. **跨平台**：音频端点/直播读回仅 Windows，非 Windows 返回空端点并保留设置行；
   QQ webhook 只绑 127.0.0.1；无 QtMultimedia 时音频路由 `unavailable` 保持旧行为。
5. **文档/视觉**：本节 + L144–L148 + `PR-REPORT-FEEDBACK-BATCH3-2026-10-31.md` +
   `INTEROP-ARCHITECTURE.md` + `INDEX.md` 登记；离屏截图见 `.scratch/daily/` 与
   `.scratch/capture_market_progress.py` 产物。

### 2026-11-01 — petcore 批次 5：闲置降帧（`idle_low_fps_enabled`）

| 键 | 默认 | 作用域 | 披露 | 依赖 / 失败路径 | 搜索别名 |
|---|---|---|---|---|---|
| `idle_low_fps_enabled` | `True` | 本宠 | primary | 30 秒无交互后动画隔帧播放（帧序列 divisor=2，24→12fps；用户 2x 播放时 48→24fps）。点击/拖动/滚轮/右键菜单/手动播放/取消隐藏立即恢复全速；锁屏、拖拽、探头、击飞期间不降帧；关闭后只保留 1Hz 门控检查（常数开销），不调用 divisor。新增键，老配置取默认；无旧键/旧入口迁移。与主分支默认（关）相反：本批按用户「静息 CPU 还能降吗」的明确要求默认开，设置页可关。 | 闲置降帧 / 省电 / CPU / 卡顿 |

### 2026-11-01 — 素材包下载镜像策略（`pack_mirror_policy`）

用户需求原文：「能否在下载的时候使用镜像之类的？」

| 项 | 内容 |
|---|---|
| 键 | 全局 `pack_mirror_policy`：`auto`（默认）/ `mirror` / `github`，非法值归一为 `auto` |
| 归属 | 「常规 → 数据 → 下载镜像」（素材包两行之后） |
| 为什么准入 | 同一份包有两套源，快慢取决于用户所在网络（GitHub 直链快但会抖、jsDelivr 镜像慢但通）；哪个更好只有用户所在地知道，应用无法稳定推断 |
| 明确不加键 | 连接数（沿用市场页的 `market_download_connections`）、分段大小、超时都是实现参数 |
| 语义 | 只决定**先试哪套**：任何一套失败都会自动换另一套，所以三个取值都不会让下载彻底不可用 |
| 实时性 | 下拉即写配置 + `changed`；「取消」按快照回滚（同本页其它开关） |
| 搜索 | 行内文案 + `search_keys`（下载镜像/镜像/mirror/jsdelivr/加速/源）自动进索引 |
| 测试 | `tests/test_petcore_pack_download.py`（`policy=mirror` 先分片、`policy=github` 不碰分片、未知值按 auto）、`tests/test_petcore_settings_assets_links.py`（写入/回滚/搜索）、`tests/test_petcore_config_scope.py`（归一化与全局作用域） |


### 2026-11-13 — petcore 反馈批次 4：新增 6 个键（朝向 / 岛按钮 / 气泡风格 / 岛全屏 / 拖动倾斜）

| 键 | 默认 | 作用域 | 归属行 | 披露 | 依赖 / 失败路径 | 搜索别名 |
|---|---|---|---|---|---|---|
| `anim_facing_default` | `"left"` | 本宠 | 外观与交互 → 大小与外观 →「动画朝向 → 素材默认朝向」 | primary | 生成出来就朝右的自定义角色改成 `right`；只影响镜像，不改移动/转向数学。非法值归一为 `left`。新增键，老配置取默认。 | 动画朝向 / 左右反了 / 镜像 / facing |
| `anim_facing_groups` | `{}` | 本宠 | 同上「分组朝向」（待机/移动/转向/点击/拖拽/其他动作） | advanced（同一卡内六个下拉，全默认时无副作用） | 组覆盖优先于默认；「跟随默认」= 不写键；未知组/非法值归一化丢弃。 | 分组朝向 / 待机朝向 / 拖拽朝向 |
| `island_show_toggle_button` | `True` | 全局 | 外观与交互 → 灵动岛 →「显隐桌宠按钮」 | primary | 关掉后卡片只留刷新余额/设置/清除消息；点击走 `CoreHost._toggle_pet_visible`。写配置即 `changed`，取消按快照回滚。 | 灵动岛 / 显隐桌宠 / 隐藏按钮 |
| `self_talk_bubble_style` | `"classic_top"` | 本宠 | 互动与物理 → 点击台词/自言自语 →「气泡」卡 | primary | 五条预设白名单；下一句气泡生效（`PetWindow.say` 每次都同步）。旧壳同名键已补进迁移别名，升级保留用户选择。 | 气泡类型 / 气泡样式 / 水泡 / 玻璃 / 纸感 / 暖黄 |
| `island_hide_fullscreen` | `False` | 全局 | 外观与交互 → 灵动岛 →「全屏时隐藏」 | primary | 与 `auto_hide_fullscreen` 共用探测器：任一开着就起表；宠物隐藏由 `set_hide_pets(auto)` 单独门控。默认不勾 = 保持升级前行为；非 Windows 置灰。 | 灵动岛 / 全屏 / 自动隐藏 |
| `drag_lean_enabled` | `True` | 本宠 | 互动与物理 → 拖拽与投掷 →「拖动倾斜」 | primary | 关掉后 `MotionController` 不积分倾角；只影响渲染，不改拖拽/抛掷位置。 | 拖动倾斜 / 牵引 / 旋转 / lean |

准出对应：每个键都有默认值 + 归一化 + 持久化 round trip（`tests/test_petcore_anim_facing.py`、`tests/test_petcore_settings.py`、`tests/test_petcore_isle*`、`tests/test_petcore_fullscreen_hide.py`、`tests/test_petcore_drag_lean.py`、`tests/test_petcore_bubble_styles.py`）；取消/关闭按打开时快照回滚（`discard_changes`）；新增键都不改变既有键的默认值与迁移。全局/本宠归属由 `GLOBAL_CONFIG_KEYS` 与现有 `ScopedConfig` 路由决定，没有第二份真值。


### 2026-11-13 — petcore 反馈批次 5：新增 5 个键（气泡回退 / 倾斜强度 / 工作锁 / 手机版 / 键盘控制 / 回收站）

| 键 | 默认 | 作用域 | 归属行 | 披露 | 依赖 / 失败路径 | 搜索别名 |
|---|---|---|---|---|---|---|
| `drag_lean_strength` | `30` | 本宠 | 互动与物理 → 拖拽与投掷 →「倾斜强度」 | primary | 0–100；0 关闭，100% = 24°，默认 30% ≈ 7.2°。只影响渲染倾角，不改拖拽/抛掷位置。 | 拖动倾斜 / 倾斜强度 / 牵引 / lean |
| `work_animations_only` | `True` | 本宠 | 互动与物理 → 动画 →「工作时只播工作动画」 | primary | `notify_agent_state("working")` 时只选 `GraphType.WORK` 的 `B_LOOP`；当前角色没有 work 素材时保持 idle，不伪造；拖拽/探头/甩飞/锁屏不锁。 | 工作动画 / 工作时 / 只播工作 / work |
| `chat_layout` | `"desktop"` | 全局 | AI 对话 → 对话窗外观 →「窗口布局」 | primary | `desktop|phone`；手机版是单栏 + 会话抽屉 + 底部视图 chips。下次打开对话窗生效；标题栏手机图标可立即重建窗口。 | 对话窗布局 / 手机版 / phone / chat layout |
| `chat_trash_retention_days` | `30` | 全局 | AI 对话 → 对话窗外观 →「回收站保留天数」 | primary | 0–365；0 = 不自动清理。删除会话先进回收站；`_ensure`/建窗时 `purge()` 一次，不新增常驻定时器。 | 回收站 / 删除恢复 / 保留天数 / trash |
| `hotkey_keyboard_move` | `"Ctrl+Alt+M"` | 全局 | 外观与交互 → 交互 →「键盘控制快捷键」 | primary | 至少一个修饰键；注册失败必须设置行/气泡可见（本行已回填 `(ok, message)`）。控制模式本身是会话态，不落盘。 | 键盘控制 / WASD / 方向键 / 控制移动 / hotkey |

准出对应：`test_petcore_settings.py`（倾斜强度/工作锁/键盘快捷键行）、
`tests/test_petcore_chat_phone.py`（布局切换/手机骨架/对比度）、
`tests/test_petcore_chat_trash.py`（回收站/保留天数）、
`tests/test_petcore_work_animations.py`、`tests/test_petcore_keyboard_drive.py`、
`tests/test_petcore_settings_cli.py`（schema 集合与写入校验）。取消/关闭仍按打开时快照回滚；
`chat_layout`/`chat_trash_retention_days` 在 AI 对话扩展页内，扩展未安装时仍可通过
`petcore settings set` 写入。


### 2026-11-14 — petcore 反馈批次 6：新增 1 个键（朋友的酒模式）

| 键 | 默认 | 作用域 | 归属行 | 披露 | 依赖 / 失败路径 | 搜索别名 |
|---|---|---|---|---|---|---|
| `music_buddy_wine_mode` | `False` | 全局 | 音乐 → 播放与唱歌 →「朋友的酒模式」 | primary | 识别到音乐时每秒压缩回弹一次；暂停/停止即停；强度/次数沿用 `click_squash_*`。拖拽/抛掷/探头/击飞不叠加第二套形变。只影响渲染，不改动画与位置。 | 朋友的酒 / Q弹 / 压缩 / 回弹 / 音乐 / music |

准出对应：`tests/test_petcore_buddy_wine.py`（playing 每秒一次、关闭不发、暂停不发、
接管态 no-op）、`tests/test_petcore_settings_cli.py`（schema/CLI 可见）、
`tests/test_petcore_settings.py`（音乐设置页复选框）。扩展未安装时仍可用
`petcore settings set music_buddy_wine_mode true` 写入全局配置。


### 2026-11-15 — petcore 反馈批次 7：新增 1 个键（朋友的酒 BPM）

| 键 | 默认 | 作用域 | 归属行 | 披露 | 依赖 / 失败路径 | 搜索别名 |
|---|---|---|---|---|---|---|
| `music_buddy_wine_bpm` | `132` | 全局 | 音乐 → 播放与唱歌 →「弹跳节奏」 | primary | Q 弹节流间隔 = `60 / bpm` 秒，范围 60–200，越界/非法值钳制；只在「朋友的酒模式」开启且识别到在播时生效。只改节奏，不改动画/位置；暂停/停止不发。 | 朋友的酒 / BPM / 弹跳频率 / Q弹 / 压缩 / 回弹 / 音乐 / music |

准出对应：`tests/test_petcore_buddy_wine.py`（132 BPM 默认、60/200 边界、暂停不发、接管态 no-op）、
`tests/test_petcore_music_mod.py`（manifest 1.4.0）、`tests/test_petcore_settings_cli.py`（schema 集合/类型/范围）。
扩展未安装时仍可用 `petcore settings set music_buddy_wine_bpm 140` 写入全局配置。
