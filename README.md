# 大肥鱼桌宠 · dsh-pet-indesktop

大肥鱼是一款用 Python 和 PySide6 开发的桌面宠物。**4.5** 内置肥鱼助手，**5.0 PetCore** 采用「桌宠核心 + Mod」新架构。两版都能独立运行，无需安装 DSH。

[下载与版本选择](#下载与版本选择) · [从源码运行](#从源码运行) · [代码导航](#代码导航) · [开发一个 Mod](#开发一个-mod) · [测试与验证](#测试与验证) · [打包与发布](#打包与发布) · [参与贡献](#参与贡献)

## 下载与版本选择

| 下载 | 主要用途 | 安装提示 |
| --- | --- | --- |
| [**v4.5.0**](https://github.com/MerZlin/dsh-pet-indesktop/releases/tag/v4.5.0)<br>旧架构最新版 | 用肥鱼助手整理文件、执行命令，也能安排定时任务，保留原有的 AI 对话和记忆。 | 选完整版，首次安装后在「设置 → 功能」勾选「AI 对话」和「肥鱼助手」并重启。只想养桌宠可选 `pet-only`。 |
| [**v5.0.0**](https://github.com/MerZlin/dsh-pet-indesktop/releases/tag/5.0.0)<br>PetCore | 让几只小肥鱼陪你工作、听歌、寄回旅行明信片。想加新玩法，可以自己写 Mod。 | Windows 安装版可从 14 款官方扩展中按需选装，便携版只带核心。5.0 的 AI 对话扩展不含 4.5 的肥鱼助手。 |

<img src="https://raw.githubusercontent.com/MerZlin/dsh-pet-indesktop/08799493f6856dce74c63131b22894dafda2f1e9/states.jpg" alt="5.0 小肥鱼的 11 种状态，包括工作、跳舞、玩魔方" width="49%"> <img src="https://raw.githubusercontent.com/MerZlin/dsh-pet-indesktop/08799493f6856dce74c63131b22894dafda2f1e9/travel.jpg" alt="5.0 旅行肥鱼扩展寄来的双子星观象台明信片" width="49%">

*左图是 5.0 核心提供的 11 种状态，右图是「旅行肥鱼」Mod 寄回的明信片。*

两版均提供 Windows x64、macOS（Apple Silicon）和 Linux x86_64 下载。**请分目录安装**，不要互相覆盖 `_internal`。迁移前先退出 4.5 并备份配置，再到 5.0 的「设置 → 常规 → 数据 → 导入旧配置」预览可导入的设置。

<details>
<summary>4.5 常用设置与排查</summary>

- **AI 对话**　打开「桌宠设置 → AI 与对话」配置服务商和模型，点击侧栏「保存并退出」。也可从托盘的「AI 设置」进入。
- **设置生效时间**　大多数设置保存后立即生效，少数几项要重启或重新登录才生效。常见的三个例外中，修改 `允许桌宠跨屏` 或 `直播捕获兼容` 后要重启桌宠，授予 `帧率采集权限` 后要注销并重新登录。
- **随桌宠启动 dsh 服务**　要同时开启 DSH 联动，否则不会拉起服务。关闭自启开关后，已启动的 dsh web 通常会在退出桌宠或关闭联动时停止。例外是拉起探测期间关闭开关，桌宠会立即停止刚启动的实例。

### 全局快捷键

在「设置 → 互动 → 快捷键」中可以绑定 AI 对话、看看屏幕和截图提问。三项默认全空，组合键须带修饰键。只有 Windows 会注册全局快捷键，其他平台仅保存设置。

[4.5 发布与升级说明](docs/RELEASE-v4.5.0.md) · [旧版详细教程（历史存档）](https://github.com/MerZlin/dsh-pet-indesktop/blob/f51f578b89e422ee47eb39c42438b22c7e18e35f/README.md#使用教程)

</details>

## 从源码运行

两套程序共用 [Python 依赖清单](requirements.txt)。以下示例使用 Python 3.12，克隆后在仓库根目录执行。

```bash
git clone https://github.com/MerZlin/dsh-pet-indesktop.git
cd dsh-pet-indesktop
```

**Windows · PowerShell**

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

**Linux / macOS · Bash**

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt -c packaging/petcore-posix-constraints.txt
```

这里使用 5.0 构建时的 [POSIX 依赖约束](packaging/petcore-posix-constraints.txt)。复现 4.5 CI 时按 [PR 工作流](.github/workflows/pr-test.yml) 安装依赖。Linux 的系统库、中文输入法和 XWayland 设置见 [POSIX 指南](docs/PETCORE-POSIX.md)。

| 开发目标 | 命令 | 说明 |
| --- | --- | --- |
| 启动 4.5 | `python -m pet` | 源码入口包含 AI 对话和肥鱼助手模块。Windows 的 `run.bat` 也走这一入口。 |
| 自检 5.0 | `python -m petcore --root .scratch/dev-data --check --strict` | 不打开桌宠窗口。查看输出中的 `strict.problems`，正常时为空列表。 |
| 启动 5.0 | `python -m petcore --root .scratch/dev-data --character shenshen` | 将开发数据与日常使用的配置分开。Linux 的 Wayland 会话可在命令前加 `QT_QPA_PLATFORM=xcb`。 |

### 4.5 肥鱼助手与 Rust 引擎

开发 5.0 核心、编写 Mod 或运行 4.5 基础桌宠都可以直接从 Python 开始。要让 4.5 肥鱼助手执行任务，或运行依赖真实引擎的测试，需要先准备 `pet-harness`。4.5 完整版安装包已经附带引擎。

从源码开发时，参考 [CI 中的 Harness 检出和构建步骤](.github/workflows/pr-test.yml)，在单独的目录检出[工作流指定的 Harness 源码](https://github.com/MerZlin/dsh-pet-indesktop/tree/ae50c45283e2452d53a057c8099f7f6dda56fd3a)，进入该目录运行 `cargo build --release -p pet-harness`。将 `PET_HARNESS_BIN` 指向生成的可执行文件，构建 4.5 安装包时再将 `PET_HARNESS_SOURCE` 指向 Harness 源码根目录。引擎定位规则见 [locate.py](pet/harness_client/locate.py)。

排查助手问题时，从 [面板入口](pet/assistant/entry.py) 查看功能开关与窗口创建。发送、停止和审批操作由 [HarnessLane](pet/assistant/harness_lane.py) 处理。需要核对请求和响应时，查看 [客户端协议](pet/harness_client/protocol.py) 和 [协议测试](tests/test_harness_client_protocol.py)。

## 代码导航

| 要改什么 | 4.5 · [pet/](pet/) | 5.0 · [petcore/](petcore/) |
| --- | --- | --- |
| 启动与退出 | [入口](pet/__main__.py) → [AppShell](pet/app.py) 管理托盘、共享服务和桌宠实例 | [CLI](petcore/cli.py) → [CoreHost](petcore/ui/app.py) 装配服务和扩展 |
| 多宠与窗口 | [OverlayShell](pet/overlay_shell.py) 调度精灵，[ScreenHost](pet/screen_host/host.py) 管理屏幕内的布局和碰撞 | [PetManager](petcore/ui/pet_manager.py) 管理多只桌宠，每只都有独立的 [PetWindow](petcore/ui/pet_window.py) |
| 动画与交互 | [MovieLibrary](pet/library.py) 管理媒体，[PetWindow](pet/window.py) 负责直播捕获模式下的独立窗口 | [engine/](petcore/engine/) 计算动作和几何，[media/](petcore/media/) 负责解码，[ui/](petcore/ui/) 处理 Qt 事件 |
| 配置与设置 | [配置](pet/config.py) 区分全局与单宠数据，[设置窗口](pet/modern_settings_dialog.py) 组织页面 | [设置定义](petcore/settings_schema.py)、[设置界面](petcore/ui/settings/) 和 [旧数据迁移](petcore/migration/) |
| 业务功能 | [AI 对话](pet/chat/)、[肥鱼助手](pet/assistant/) 与 [Harness 客户端](pet/harness_client/) | [Mod 加载器](petcore/mods/feature.py) 通过 [HostPorts](petcore/contracts/host.py) 向扩展提供能力 |

**两套运行时各自独立。** 5.0 不导入 `pet`，4.5 也不需要安装 PetCore。修改 [角色包](assets/characters/) 或 [Hermes 桥接](integrations/hermes-pet-bridge/) 时要同时验证两版。两版各有自己的 DSH 桥接插件，注册时使用同一标识。要切换接收事件的版本，请在该版本中重新注册插件并重启 DSH。

- **4.5 数据**　源码默认目录为 `dsh-pet-standalone`，打包版按变体分目录。全局设置在 `config.json`，每只宠物的资料在 `config-slot-N.json`，当前启用的宠物记录在 `overlay-active-pets.json`。
- **5.0 数据**　默认目录为 `dsh-pet-core`。调试时让自检、安装 Mod 和启动命令使用同一个 `--root`，避免把扩展装到另一个实例。
- **默认位置**　Windows 从 `%APPDATA%`、macOS 从 `~/Library/Application Support/`、Linux 默认从 `~/.config/` 查找上述目录。5.0 在 Linux 上优先读取 `XDG_CONFIG_HOME`。详见 [4.5 配置路径](pet/config.py) 和 [5.0 路径解析](petcore/paths.py)。

## 开发一个 Mod

以 5.0 的 [待办提醒](examples/petcore-mods/reminder.todo/) 为例。[mod.json](examples/petcore-mods/reminder.todo/mod.json) 声明扩展标识、兼容版本和所需权限。[create_host](examples/petcore-mods/reminder.todo/host/factory.py) 注册「待办提醒」菜单和「待办」设置页，把提醒逻辑交给 [TodoRuntime](examples/petcore-mods/reminder.todo/host/runtime.py)。

功能 Mod 会执行代码，使用 `--allow-feature-mods` 前请确认数据目录中的扩展都可信。

```bash
python -m petcore --root .scratch/dev-data mods validate examples/petcore-mods/reminder.todo
python -m petcore --root .scratch/dev-data mods install examples/petcore-mods/reminder.todo
python -m petcore --root .scratch/dev-data --allow-feature-mods --check --strict
python -m petcore --root .scratch/dev-data --allow-feature-mods
```

第三步输出的 `mods` 列表应包含 `reminder.todo`，且 `enabled` 为 `true`。启动后从右键菜单打开「待办提醒」。

- **修改后重试**　`mods install` 会复制文件。改完样板后先退出开发实例，在第二条命令末尾加 `--force` 替换开发目录里的同名扩展，再自检并启动。
- **版本号**　桌宠发行版为 `5.0.0`，[Core 内部版本](petcore/__init__.py) 为 `0.5.0`。清单的 `core_requires` 按 Core 版本判断兼容性。
- **扩展边界**　通过宿主端口访问通知、语音和存储。纯逻辑放在独立模块中，Qt 对象留在所属线程，跨线程用排队信号传递结果。
- **更多样板**　从 [官方示例](examples/petcore-mods/README.md) 选择类似功能。字段规则见 [Mod 格式](docs/PETCORE-MOD-FORMAT.md)，生命周期和接入步骤见 [开发指南](docs/PETCORE-MOD-DEVELOPMENT.md)。

## 测试与验证

先跑改动涉及的用例，再扩大范围。下列命令在仓库根目录执行。无桌面环境先设置 `QT_QPA_PLATFORM=offscreen`，验证真实窗口、跨屏和输入穿透时恢复原生桌面环境。

```bash
python -m ruff check pet/ petcore/ tests/
python -m pytest -q tests/test_architecture.py tests/test_overlay_shell.py
python -m pytest -q --noconftest -p tests.petcore_pytest tests/test_petcore_architecture.py tests/test_petcore_manifest.py
```

**5.0 独立套件**通过 `--noconftest` 跳过旧版测试配置，再用 `-p tests.petcore_pytest` 加载自己的夹具。下面的命令需要 Bash 展开文件名，Windows 可使用 Git Bash。桥接测试使用 Node.js 20，与 CI 一致。

```bash
python -m pytest -q --noconftest -p tests.petcore_pytest tests/test_petcore_*.py
node --test tests/test_petcore_bridge_*.js
node petcore/integrations/dsh-pet-bridge/verify_import.mjs
```

本地整仓测试使用 `python -m pytest -q`。[PR 检查](.github/workflows/pr-test.yml) 先运行 PetCore 独立套件，再运行 4.5 桥接、[主分片](scripts/ci_shards.py) 和隔离测试。分片需要真实 Harness，搭建环境时也要按工作流[校验 Harness 原因码](scripts/ci_harness_registry.py)。改动跨越两套程序时，分别检查各步骤的结果。更多验证路径见 [验收测试](docs/ACCEPTANCE_TESTS.md) 与 [双版本隔离报告](docs/PR-REPORT-PETCORE-ISOLATION-2026-12-27.md)。

## 打包与发布

| 平台 | 4.5 | 5.0 |
| --- | --- | --- |
| Windows x64 | [build_onedir.ps1](scripts/build_onedir.ps1) 的 `-Variant webm-chat`（完整版）和 `-Variant webm`（纯桌宠） | [build_petcore.ps1](scripts/build_petcore.ps1)，加 `-Installer` 生成安装包 |
| macOS arm64 | [build_macos.sh](scripts/build_macos.sh) | [build_petcore_macos.sh](scripts/build_petcore_macos.sh) |
| Linux x86_64 | [build_linux.sh](scripts/build_linux.sh) | [build_petcore_linux.sh](scripts/build_petcore_linux.sh) |

- **4.5**　按 [目录打包说明](docs/ONEDIR_PACKAGING.md) 准备帧序列、引擎和随包资源。Windows 默认输出到 `dist-onedir/`。
- **5.0**　按 [PetCore 构建指南](docs/PETCORE-GUIDE.md#候选构建) 准备依赖。Windows 默认输出到 `dist-petcore/`。Linux 和 macOS 的 [候选工作流](.github/workflows/petcore-posix-candidate.yml) 会执行严格自检与原生依赖审计，产物作为 Actions 工件保存。
- **标签**　现有 `build-*.yml` 监听 `v*` 标签并发布 4.5 架构的产物。两个正式版的 Git 标签分别是 `v4.5.0` 和 `5.0.0`。发布 PetCore 前先确认工作流触发范围，避免混入另一套程序。

## 参与贡献

1. 先读 [工程约定](AGENTS.md) 和 [文档索引](docs/INDEX.md)。修改 4.5 可从 [开发交接](docs/DEV-HANDOVER.md) 入手，修改 5.0 先看 [PetCore 约定](petcore/AGENTS.md)、[架构图](docs/PETCORE-ARCHITECTURE-MAP.md) 和 [开发日志索引](docs/PETCORE-LOG-INDEX.md)。
2. 修改设置或角色资源前分别查看 [设置变更规则](docs/SETTINGS-CHANGE-GATES.md) 和 [动画素材流程](docs/ASSET-PIPELINE.md)。提交行为修复时，先用公开入口复现，再附回归用例。
3. 按仓库要求执行 Ruff、全量测试和受影响时序用例的三轮高负载复测。按 [PR 报告模板](docs/PR-REPORT-TEMPLATE.md) 记录文件变化、性能数据与实机结果，纯文档改动在 PR 中注明豁免理由。

[提交问题或建议](https://github.com/MerZlin/dsh-pet-indesktop/issues)时，请写明 **4.5 或 5.0、系统、安装方式、复现步骤**，涉及扩展时附上 Mod 名称和版本。分享日志前请移除密钥、私人对话和个人路径。

## 许可证与致谢

项目代码采用 [MIT 许可证](LICENSE)。第三方素材、组件与随包二进制文件的授权见 [第三方声明](THIRD_PARTY_NOTICES.md)。

本项目改自 [PC2005-cloud/dsh-pet](https://github.com/PC2005-cloud/dsh-pet)，沿用了原项目的交互思路和动画素材。感谢 [klxxya](https://github.com/klxxya) 为 [4.5 肥鱼助手](https://github.com/MerZlin/dsh-pet-indesktop/pull/463) 作出的贡献，也感谢所有参与制作、测试和反馈的朋友。

<details>
<summary>更多贡献者与项目来源</summary>

- [MeteorNOX/DeepSeek-Balance-Whale-Widget](https://github.com/MeteorNOX/DeepSeek-Balance-Whale-Widget) 提供了 DeepSeek 余额气泡的设计参考。
- [ushio2026-alt](https://github.com/ushio2026-alt) 重构了右键菜单、设置和 AI 对话窗口，改进了多开孵化、彩蛋入口与 CI 测试稳定性（#11、#12、#13）。
- [klxxya](https://github.com/klxxya) 参与开发了拖拽物理、全屏隐藏、主动陪伴与 Agent 联动，持续改进灵动岛、单进程多宠架构和歌词采样。详见 [v4.3.0 致谢](docs/RELEASE-v4.3.0.md)。
- [lscatfish123-cell](https://github.com/lscatfish123-cell) 修复了 Windows 自动隐藏任务栏时桌宠误隐藏的问题（#18）。
- [klxxya](https://github.com/klxxya) 和 [李玉清](https://github.com/MerZlin/dsh-pet-indesktop/pull/272) 修复了设置保存、穿透和 macOS 窗口可见性问题。感谢 **Xaisx-sys** 为 #271 提供定位和对照实验。署名 `syf` 的拖拽、Markdown、设置页、截图问答与歌词改进见 [v4.3.1 记录](docs/RELEASE-v4.3.1.md)。
- 感谢 [Viteyun](https://github.com/Viteyun)、[Lorin1470](https://github.com/Lorin1470)、[YukidokeAzarea](https://github.com/YukidokeAzarea)、[zangxx66](https://github.com/zangxx66) 和 Bilibili 的观众们提供问题报告、实测反馈与建议。

</details>
