# 决策记录：隐藏插件市场 + 官方资源与 DLC 按需下载中心 + 本地模型托管一条龙

> 日期：2026-12-01
> 基线分支：`feat/petcore-vpet-architecture`
> 相关文档：[`PETCORE-MARKET.md`](PETCORE-MARKET.md)、[`LOCAL-MODELS.md`](LOCAL-MODELS.md)、[`PETCORE-MOD-FORMAT.md`](PETCORE-MOD-FORMAT.md)

## 已确认决策（D1–D7）

### D1｜暂不运营第三方开放插件仓库，隐藏设置页「插件市场」入口
- **结论**：默认不在设置页「扩展管理」左侧导航显示「插件市场」，并将缺少扩展的引导文案收敛至「资源与 DLC」；保留底层 `petcore/market/`、`page_market.py` 与 `petcore market` CLI 代码不强删。
- **理由**：当前官方第三方索引仓库尚未投入运营，默认暴露空仓库会误导用户；保留底层与 `show_market=True` 开关便于未来开放第三方仓库时复用。

### D2｜统一底层清单 + 独立「资源与 DLC」侧栏页 + 快捷直达
- **结论**：设置侧栏新增独立页 **「资源与 DLC」**（key = `dlc`）；同时把「常规 → 数据」中写死 `shenshen` 的两行重复 `PackRow` 收敛为一条 **「在线素材包与 DLC」** 快捷行，并在「API 与账户 → 本地模型指南」顶部加装快捷直达按钮。
- **理由**：后续每次新增官方素材包、本地模型、功能扩展或小游戏 DLC，用户都能在同一个页面按分类发现与单包管理，无需反复改动设置页结构。

### D3｜官方清单地址与下载源策略
- **结论**：复用测试仓库 `MerZlin/Animations` 新增统一清单 `dlc-index.json`（保留旧版 `packs-index.json` 兼容老客户端，新客户端遇到旧格式 `packs[]` 时自动适配）；下载域名白名单覆盖 **GitHub / 公益镜像 / jsDelivr 分片 / Gitee** 与 **ModelScope / HuggingFace / hf-mirror**（及对应官方 LFS/OSS CDN 跳转）。
- **理由**：老客户端不发版不断链；多 GB 的 GGUF 模型受限于 GitHub Release 2 GiB 上限，必须走 ModelScope / HF 等大文件直连源。

### D4｜统一支持的 DLC 类型（5 类）
- **结论**：一套引擎按 `kind` 分流处理以下 5 类 DLC：
  1. `character_pack`：角色素材包（动态列表、单包下载、原子替换更新、导入与卸载）
  2. `local_llm`（拆为 `local_llm_runtime` 运行时 + `local_llm_model` 模型）：按需下载、本地绑定与托管运行
  3. `feature_mod`：官方功能扩展（受 `allow_feature_mods` 约束、剔除 `.trusted`、交叉校验 `mod.json`）
  4. `standalone_dlc`：独立小游戏 / 外部工具（解包至 `<data_root>/dlc/<id>/`，更新保留存档目录，提供一键启动/卸载）
  5. `content_mod`：轻量人设卡/台词/音效包（`mods.install` + 热重载）
- **理由**：未来新增同类包只需上传包体并更新 `dlc-index.json`，老客户端直接刷出并单独下载；不认识的新 `kind` 或更高 `min_core_version` 降级提示「更新桌宠本体后可下载」，不崩溃。

### D5｜本地模型一条龙范围
- **结论**：采用 **完全托管 `llama-server` 子进程 + 自动写 `api.json`**。运行时与 `.gguf` 模型分离按需下载（均不打进初始安装包），同时支持 **直接绑定本地已有 `.gguf` 文件**；首期拿本机 `E:\Work\gemma-4-E4B-it-UD-IQ3_XXS.gguf` 真机端到端跑通。`local_llm_autostart` 默认为 **`False`**。
- **理由**：避免小白手写命令行或踩漏 `--jinja --reasoning off` 导致空气泡；默认不自启避免未告知就占用 2.5–4 GB 内存。

### D6｜更新感知与新上架提示
- **结论**：打开「资源与 DLC」页自动刷新并把「可更新 / 新上架」排在前列高亮；应用启动后延迟后台静默检查一次（遵守 6 小时磁盘缓存），有未读新内容或可更新项时仅在设置侧栏显示轻量角标 `资源与 DLC (N)`（不弹窗、不冒泡）。
- **理由**：兼顾老用户发现率与零打扰体验。

### D7｜磁盘、用户文件与安全红线
1. **角色包更新不撞「已存在」**：仅 DLC 通道传 `force=True` 原子替换；用户手动导入仍保持不覆盖已有角色。
2. **独立 DLC 程序与个人数据隔离**：程序装在 `<data_root>/dlc/<id>/` 并支持更新时保留 `preserve_paths`，用户数据约定在 `<data_root>/dlc-data/<id>/`。
3. **大模型防撑爆 C 盘与防误删**：下载的模型目录（默认 `<cache_root>/dlc-models` 或用户自定义大盘目录）不放进 `storage/roots.py::CACHE_PARTS`，防止「清空缓存」误删数 GB 模型；本地手工绑定的 `.gguf` 移除时只删记录，**绝不删外部原文件**。
4. **Windows Smart App Control 友好报错**：启动独立工具或 `llama-server.exe` 捕获 `winerror in (4551, 3077)` 并输出明确提示，不崩溃。
