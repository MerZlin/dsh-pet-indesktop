# 桌宠状态、点击与拖动动画和设置搜索 · 2026-12-19

基线 `bfdd098f` 的本地工作区，接续 [L222 分段试行版](PR-REPORT-PETCORE-ACTION-LOOP-2026-12-19.md)。见 [索引](INDEX.md) 和 [开发记录 L223](PETCORE-LOG.md)。构建包含工作区既有 DLC 改动，未覆盖用户安装。

## 一、核心特性

「桌宠控制 → 设置状态」按当前宠物可播放的校准素材生成。随包角色有 11 种状态。手动状态优先于 AI，抛掷结束恢复指定状态。「恢复自动」先播收尾，再响应当前 AI 状态。切换角色或重启清除临时选择。跳跃仅循环现有空中画面，不改变物理高度。自定义角色如无匹配切点，将显示暂无可用状态。手动状态和动画页的选择器共用列表。

「互动与物理 → 点击与音效」开头集中放置拖动和点击保留开关。两个选项都按宠保存，默认关闭，支持桌面各端，无新增外部依赖。`drag_keep_animation` 沿用原值，`click_keep_animation` 缺失或非法时恢复关闭。勾选立即生效，保存或正常关闭落盘，取消恢复快照。点击保留时不切片段、不取消移动，继续使用已有音效、Q 弹与气泡配置。普通点击回旋直接开始，原有直接回旋模式仍按其独立规则执行。拖动时甩飞仍切到飞行情境。

## 二、修改文件说明

统计使用 `git diff --numstat`，与 L222 共用的文件用本轮起始副本作 `git diff --no-index --numstat`。仅列本次增量。无删除文件。

| 文件 | 增删 | 改动理由 |
|---|---:|---|
| `petcore/engine/action_loop.py` | +26/−0 | 给睡眠、进食、腾空等 10 个动作补充切点和状态名称。 |
| `petcore/ui/pet_window.py` | +96/−11 | 保存每宠的临时选择，处理 AI、拖拽与收尾，单击可保留动画进度。 |
| `petcore/ui/edge_probe.py` | +1/−1 | 避免边缘探头打断手动状态。 |
| `petcore/ui/pet_social.py` | +1/−0 | 排除正在保持状态的自动互聊候选。 |
| `petcore/engine/menu_catalog.py` | +1/−0 | 为无界面菜单目录登记入口。 |
| `petcore/menu_templates/petcore-default-v1.json` | +1/−0 | 默认将设置状态放在桌宠控制开头。 |
| `petcore/ui/menu_layout.py` | +1/−0 | 保持内置回退模板同步。 |
| `petcore/ui/menu_actions.py` | +21/−0 | 按角色列出可用状态和当前勾选。 |
| `petcore/ui/menu_model.py` | +36/−1 | 展示时分为移动、窗口、多宠和系统四组，保留用户布局及别名。 |
| `petcore/config.py` | +2/−0 | 新增点击开关默认值和布尔校验。 |
| `petcore/settings_schema.py` | +2/−1 | 对齐两个开关的公开名称。 |
| `petcore/ui/settings/coverage.py` | +1/−0 | 登记状态菜单对应设置行。 |
| `petcore/ui/settings/base.py` | +4/−3 | 匹配按钮文字与辅助名称，剔除不可定位的隐藏提示。 |
| `petcore/ui/settings/dialog.py` | +6/−4 | 动态检索行文案，切换搜索结果时打开对应子页。 |
| `petcore/ui/settings/manual_content.py` | +2/−2 | 更新内置手册的菜单路径。 |
| `petcore/ui/settings/page_interaction.py` | +49/−7 | 新增状态选择器，移动拖动开关，新增点击开关与别名，取消后重建变更基准。 |
| `petcore/ui/settings/page_pets.py` | +3/−1 | 生成与收回子宠按钮兼容菜单名称。 |
| `petcore/ui/settings/pages_core.py` | +6/−3 | 补角色、自启、数据目录和主屏的别名，修正移动路径。 |
| `tests/test_petcore_work_animations.py` | +139/−1 | 测状态切换、三级菜单、搜索设置同步、点击反馈和飞行恢复。 |
| `tests/test_petcore_drag_keep_animation.py` | +56/−0 | 测开关持久化、取消后再保存和菜单词定位。 |
| `docs/INDEX.md` | +2/−0 | 登记本报告。 |
| `docs/PETCORE-LOG.md` | +6/−0 | 记录本轮验证和限制。 |
| `docs/PETCORE-LOG-INDEX.md` | +1/−0 | 登记 L223。 |
| 本报告（新增） | +63/−0 | 汇总实机结果和复验方法。 |

## 三、性能分析

Windows 11 x64，Python 3.12.10，PySide6 6.12.0。仓库根设置 `PYTHONPATH=.` 和 `QT_QPA_PLATFORM=windows`，用 `.venv/Scripts/python tmp/petstate/probe.py` 及 `.venv/Scripts/python tmp/petstate/click.py` 测量真实素材与控件。下表单位为微秒，点击采样关闭网络余额和声音，搜索计时为单个互动页。

| 路径 | 次数 | 中位数 | P95 |
|---|---:|---:|---:|
| 枚举状态 | 500 | 10.3 | 14.0 |
| 循环中普通帧 | 20000 | 0.3 | 0.5 |
| 睡眠回绕含同步取帧 | 60 | 2347.75 | 2912.4 |
| 保留动画的单击处理 | 500 | 6.9 | 8.0 |
| 浅色互动页采集搜索文本 | 100 | 1374.9 | 2239.0 |
| 浅色互动页匹配拖动别名 | 100 | 1488.25 | 2681.5 |

选项只在菜单生成、状态变更、设置刷新与选择时枚举。每宠增加一个素材引用、一个布尔设置及对应控件，搜索临时列表按页面大小分配，未增加按帧增长的缓存。每次回绕沿用已有同步取帧，睡眠约每 2.27 秒读一张 WebP。没有新增常驻线程、轮询、系统调用接口或联网路径。保存复用原配置写入，动作解码复用现有缓存和线程。

## 四、实机运行记录

- `QT_QPA_PLATFORM=offscreen` 下首轮状态回归 3 项失败，搜索及点击回归另有 3 项失败。修复后菜单、工作和拖动等九文件连续三轮均 137 passed。加入点击设置后，对 `test_petcore_drag_keep_animation.py`、`test_petcore_work_animations.py`、`test_petcore_settings.py`、`test_petcore_settings_coverage.py`、`test_petcore_settings_cli.py` 运行 `python -m pytest -q` 得 96 passed。
- 上版单进程在 74% 发生访问异常，本轮 `python tmp/petstate/checks/suite.py` 分 12 批跑全部 645 个测试文件。12,242 项中 12,212 passed、24 skipped、6 failed。与此前相同的失败包括 4 项旧打包样本缺 WebView、旧构建脚本 BOM 和文档品牌词检查。未修改这些无关文件。`ruff check pet/ tests/ petcore/` 与 `git diff --check` 通过。
- `python tmp/petstate/search.py` 对测试宿主的 12 个设置页面逐一比对当前可检索内容和定位目标。此前遗漏「切换角色、开机自启、打开数据目录、移到主屏、显示余额、生小肥鱼、退出子肥鱼」。修改后这 7 个菜单名均匹配。当前 1,383 条索引文本均能找到目标，未枚举用户自行安装的所有扩展及所有条件分支。
- Windows Qt 窗口在内存中绘制，探针不抢占用户桌面。11 种状态均验证循环边界及收尾。实测 `sleep wrap seconds 2.268 highest 164`、`tail done idle`。真实鼠标事件得到 `click keep 原地小憩沉眠 132 True 1`，关闭后得到 `click normal 点击回应-开心跃动 click`。深浅两色、720/900/1100 宽度的两个开关均处于第一子页。未在 macOS 或 Linux 复测。
- 将构建进程的 `APPDATA` 隔离后运行 `pwsh -NoProfile -File scripts/build_petcore.ps1 -Clean -Installer -OutputRoot artifacts/pet-states-click-2026-12-19 -SignThumbprint <本机证书指纹>`，输出 `check: menu_template=json characters=1 builtin_images=24 daily_lines=1200 strict=True`。最终安装器 356,188,376 字节，SHA-256 为 `05ABFCF064D4BA9857521BC997BD0DB12FF9EE45B7421C6F10F74A83645A8A0E`，开发签名本机 Valid，其他电脑可能无法验证。未覆盖安装。截图、动图和探针证据位于本地安装包目录。
