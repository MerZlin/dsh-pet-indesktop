"""「使用手册 → 给 AI 的提示词」的 Mod 制作前置提示词模板（随包 import，零 Qt/零网络）。

所有模板均严格对齐 petcore 0.5.0（``api_version = "1"``、``schema = 1``）真实已实现的
扩展接口与角色包格式，不虚构未实现的端口或贡献类型；路径按当前安装/数据目录动态注入，
小白只需选择 Mod 类型、用大白话写下想法并一键复制给任意 AI 即可开始制作。
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

from ... import paths


@dataclass(frozen=True)
class ModPromptTemplate:
    """单类 Mod 的小白前置提示词定义。"""

    key: str
    label: str
    summary: str
    placeholder: str
    keywords: tuple[str, ...]
    template: str


_COMMON_HEADER = """我想为电脑上的「DSH 桌宠（petcore）」做一个属于我自己的 Mod（扩展/素材包）。
我是不太懂代码的普通用户（小白），请你全程用通俗易懂的中文带我一步步完成。

## 0. 你和我的协作方式（请先遵守）
1. 如果我下面的功能需求还不够具体，**先只问我 2–3 个简单选择题**（例如触发方式、界面样式、提醒频率），等我回复确认后再写代码；如果已经够清楚，直接输出全部文件。
2. 写代码时请给出**每个文件的完整内容**，不要用省略号、不要留 `TODO` 或半成品占位代码。
3. 最后必须给我一份**小白照着点就能跑起来的步骤**：文件放到哪里、怎么在桌宠里导入或用命令安装、如何勾选「允许功能扩展」、怎么验证生效，以及出错时看哪份日志。
4. 严格遵守下面给出的 petcore 0.5.0（`api_version = "1"`）真实接口边界，**绝对不要臆造不存在的端口、Qt 模块或扩展字段**。

## 1. 我这台电脑上的真实路径（已由桌宠自动填写）
- 程序目录：{program_dir}
- 数据目录：{data_root}
- 用户扩展安装目录：{mods_dir}
- 运行日志位置：{log_path}
- 校验/安装 CLI 命令前缀：{cli_cmd}
"""

_FEATURE_CORE_RULES = """## 2. petcore 功能扩展（feature mod）硬性规范（必守）
1. **目录结构**：
   ```text
   <mod_id>/
     mod.json
     host/
       __init__.py        # 导出 create_host
       factory.py         # create_host(context) -> FeatureDefinition
       runtime.py         # 业务与命令逻辑（严禁 import PySide6）
       settings_page.py   # 可选：继承 SettingsPage 的设置页
   ```
2. **`mod.json` 必需字段**：
   - `schema`: `1`
   - `kind`: `"feature"`
   - `id`: 全小写字母/数字/点/下划线/短横线，正则 `^[a-z0-9][a-z0-9._-]{0,127}$`（不要用 `con/prn/aux/nul/com1..9/lpt1..9`，推荐 `my.xxx`）
   - `name` / `name_zh`: 英文名与中文展示名
   - `version`: 三段语义版本，例如 `"1.0.0"`
   - `api_version`: 必须字面为 `"1"`
   - `core_requires`: `">=0.4.0,<1.0.0"`（仅在本机 0.5.0 验证可写 `">=0.5.0,<1.0.0"`）
   - `execution`: 必须为 `"host-only"`（不要写 `"worker"`，运行期未启用）
   - `entrypoint`: `"host/__init__.py:create_host"`
   - `capabilities`: 仅声明以下合法值（声明用途，不是沙箱）：
     `character.read` / `animation.request` / `speech.present` / `sound.play` /
     `notification.present` / `settings.read` / `settings.write` / `network.request` /
     `files.read` / `filesystem.user_data` / `screenshot.capture` / `process.spawn`
3. **只有 3 种真正生效的 Contribution**（`FeatureDefinition(owner=<id>, contributions=(...), ...)`，且 `owner` 必须等于 `mod.json` 的 `id`）：
   - `menu`：右键菜单项，`data={"label": "...", "command": "...", "order": 60, "icon": "chat"}`；`command` 必须与 `runtime.commands` 字典键一致；命令函数显式写 `def fn(self, slot=None):` 才会收到发起菜单的桌宠槽位（`*args/**kwargs` 收不到）。
   - `settings_page`：设置页（自动收纳到「设置 → 扩展管理」），`data={"title": "...", "order": 700, "icon": "chat"}`，配 `settings_factory=lambda host: MyPage(host)`；页面继承 `petcore.ui.settings.base.SettingsPage`，必须正确实现 `dirty()`、`confirm_save()`、`discard_changes()` 与 `keywords()`，无可见文字的行用 `add_row(..., search_keys=(...))` 或 `register_search_terms(...)` 登记。
   - `chat_view`：对话窗内的独立标签页（见对应类型说明）。
   - **不要使用** `command` / `hotkey` / `card` / `install_hook`（没有消费者）或 `sounds` / `themes` / `phrases` / `seasonal`（运行期不消费）。
4. **`HostPorts` 可用端口白名单（全部先判空 `if port is not None`）**：
   - 有实现（22 个）：`presentation`、`scheduler`、`audio`、`credentials`、`storage`、`resources`、`config`、`pets`、`interaction`、`quiet`、`reminders`、`http`、`api`、`chat`、`quick_chat`、`screen`、`screen_ask`、`system`、`speech`、`memory`、`webhook`、`worker`。
   - **恒为 `None`（绝不要用）**：`windows`、`menu`、`commands`、`input`、`capabilities`。
5. **线程与模块边界**：
   - `runtime.py` **绝不能 `import PySide6`**，也不能直接导入 `petcore.net` / `petcore.api` / `petcore.account` / `petcore.platform` / `petcore.ui`（设置页/独立视图模块除外）。
   - Qt 界面只能在 GUI 线程访问；后台线程要更新 UI 必须经 `ports.scheduler.call_later(0, fn)` 切回主线程。
   - 阻塞 I/O（`http.request`、`speech.synthesize`、`config.set`、磁盘读写）放后台线程，别卡死桌宠动画。
   - 清理逻辑一律写在 `runtime.stop()`（`Runtime.close()` 不会被调用），务必取消所有定时器和订阅（如 `scheduler.cancel_owner(OWNER)`）。
   - 宿主冻结包自带 `QtCore`/`QtGui`/`QtWidgets`/`QtNetwork`/`QtMultimedia`/`QtSvg` 和 `PySide6.QtWebView`，**没有 `PySide6.QtWebEngine*`**。
6. **配置与数据保存**：
   - 偏好键请加扩展前缀（例如 `my_tool_xxx`），通过 `config.get/set` 写入（自动落到 `config.json` 的 `extra`，单值 ≤4KB、整块 ≤64KB；严禁把运行时状态、大缓存或 API Key 写进配置）。
   - 业务数据存到 `ports.storage.data_dir(OWNER)` 下，使用「临时文件 + `os.replace`」原子写入并带 `schema_version`；API Key/Cookie 等敏感信息只能走 `ports.credentials`，绝不写配置或日志。
"""

_FEATURE_INSTALL_STEPS = """## 4. 安装与自测命令（请在回复末尾按我的真实路径写清）
- 方式 A（小白推荐，界面导入）：把整个 `<mod_id>` 文件夹压缩成 `.zip`（保证 zip 里只有一层 `<mod_id>/mod.json`），打开桌宠 **设置 → 扩展管理** → 勾选 **「允许功能扩展」** → 点击 **「导入扩展…」** 选中 zip → 点击 **「重新加载扩展」**（若含 `chat_view` 需重启桌宠）。
- 方式 B（命令行校验与安装；注意没有 `mods uninstall`，卸载命令是 `mods remove`）：
  ```powershell
  {cli_cmd} mods validate "<你的mod目录>"
  {cli_cmd} mods install "<你的mod目录>" --force --root "{data_root}"
  {cli_cmd} mods list --root "{data_root}"
  {cli_cmd} mods doctor --root "{data_root}"
  ```
- 若出问题，让我打开 `{log_path}` 搜索 `feature` 或 `mod diagnostic` 发给你排查。
"""

_USER_NEED_BLOCK = """
## 我想做的 Mod 功能需求
{user_requirement}
"""


MOD_PROMPT_TEMPLATES: tuple[ModPromptTemplate, ...] = (
    ModPromptTemplate(
        key="auto",
        label="通用 / 不确定类型（先帮我选方案）",
        summary=(
            "不确定该做成菜单功能、对话窗面板、独立小窗口还是角色包？"
            "选这个，把想法告诉 AI，它会先用大白话帮你选型再一步步实现。"
        ),
        placeholder=(
            "例如：我想让桌宠每天下午提醒我起身喝水，还能记录我连续打卡了几天，"
            "点桌宠右键就能看统计，偶尔说几句鼓励的话……"
        ),
        keywords=("通用 Mod", "做 Mod", "新手", "小白", "开发提示词", "选方案"),
        template=(
            _COMMON_HEADER
            + """## 2. 请先帮我判断应该做哪一类 Mod
根据我的需求，在下面 4 条真实可落地的路线里帮我选最合适的一种（向我用一句话解释为什么选它）：
1. **轻量互动 / 定时提醒（`kind="feature"`，菜单 + 设置页）**：加右键菜单命令、桌宠气泡/动画/语音提醒、定时任务、联网查询与设置页，无需自建复杂窗口。
2. **对话窗内嵌面板（`kind="feature"` + `chat_view`）**：把看板、清单、表单或内置网页放进桌宠对话窗的一个标签页，随对话窗切换浅色/深色主题。
3. **独立弹窗工具 / 桌面小游戏（`kind="feature"` + 自建 Qt 窗口）**：桌宠右键打开独立的 `QDialog`/`QMainWindow` 小工具或小游戏（Core 无窗口端口，窗口放独立模块在 GUI 线程惰性导入）。
4. **自定义角色素材包（`kind="content"`，无需 Python 代码）**：把 `.webm` / `.gif` / `.webp` 或 WebP 精灵表打包成可切换的新桌宠形象（注意：目前只有 `character` 内容块会被运行期加载，`sounds`/`themes`/`phrases`/`seasonal` 暂不消费）。

"""
            + _FEATURE_CORE_RULES.replace("## 2. ", "## 3. ")
            + """- 若你判断我的需求是**纯角色素材包（`kind="content"`）**：请改用 `mods/character.<id>/mod.json` + `videos/{idle,turn,move,click,drag,work,random}/` + `videos/manifest.json`（640×360 画布、`body_box`/`head_box` 按 `alpha>=128` 测量），不要在 content 包里放 `.py` 或可执行文件。

"""
            + _FEATURE_INSTALL_STEPS.replace("## 4. ", "## 5. ")
            + _USER_NEED_BLOCK
        ),
    ),
    ModPromptTemplate(
        key="interactive",
        label="轻量互动 / 定时提醒 / 菜单小工具（功能 Mod）",
        summary=(
            "适合番茄钟、喝水/久坐提醒、每日抽签、天气播报、节气彩蛋等；"
            "在右键菜单加入口，并在「扩展管理」提供专属设置页。"
        ),
        placeholder=(
            "例如：做一个番茄钟扩展，右键点「开始专注」倒计时 25 分钟，"
            "结束后桌宠弹气泡并播庆祝动画，可以在设置页修改专注时长和提醒台词……"
        ),
        keywords=("互动 Mod", "定时提醒", "番茄钟", "菜单扩展", "设置页", "feature mod"),
        template=(
            _COMMON_HEADER
            + _FEATURE_CORE_RULES
            + """## 3. 本类型（轻量互动 / 定时提醒 / 菜单小工具）专项指引
- **桌宠气泡与动画**：用 `ports.presentation`（多宠场景请先 `target = presentation.for_slot(slot) if slot is not None else presentation`），可调用 `say(text, force=True)`、`show_image(...)`、`notify(...)`、`play_animation(...)`、`play_event(...)`。
- **定时与延迟**：用 `ports.scheduler.call_every(ms, fn, owner=OWNER)` / `call_later(ms, fn, owner=OWNER)`；停止或重载时在 `stop()` 中调用 `scheduler.cancel_owner(OWNER)` 与 `reminders.cancel_owner(OWNER)`。
- **外部联网（如查天气/抓取公开 JSON）**：优先用 `ports.http` 并在后台线程发起请求，拿到结果后再 `scheduler.call_later(0, ...)` 回 GUI 弹气泡；切勿直接在 GUI 线程阻塞发网或依赖未安装的 `requests`。
- **设置页（`SettingsPage`）**：用 `self.section("...")` + `card.add_row(标签, 控件, 提示文案, search_keys=(...))` 保持和主程序一致的卡片样式；取消设置时 `discard_changes()` 必须同时还原配置值与控件显示。

"""
            + _FEATURE_INSTALL_STEPS
            + _USER_NEED_BLOCK
        ),
    ),
    ModPromptTemplate(
        key="chat_view",
        label="对话窗内嵌面板 / 网页扩展（chat_view）",
        summary=(
            "把自定义待办看板、工具箱或内置网页放进桌宠对话窗的一个标签页，"
            "支持随对话窗切换浅色/深色主题与右键菜单一键直达。"
        ),
        placeholder=(
            "例如：在对话窗里加一个「今日待办」页面，支持新增/勾选/置顶/删除任务，"
            "自动保存到本地文件，且跟随对话窗的浅色/深色模式自动变色……"
        ),
        keywords=("对话窗扩展", "chat_view", "内嵌面板", "网页扩展", "QtWebView"),
        template=(
            _COMMON_HEADER
            + _FEATURE_CORE_RULES
            + """## 3. 本类型（对话窗内嵌面板 `chat_view`）专项指引
- **声明与工厂**：
  - 在 `contributions` 加入 `Contribution(kind="chat_view", id="<view_id>", data={"label": "页面名", "icon": "globe", "order": 100})`（`label` 必填；可用图标：`add/pin/minimize/maximize/restore/exit/sidebar/globe/moon/sun/send/stop/copy/attach/clear/remove/more/retry/mic`）。
  - 在 `FeatureDefinition(..., view_factories={"<view_id>": build_view})` 中注册无参工厂；工厂内部再惰性 `from .my_view import MyView` 并返回 `QWidget` 子类（需要 `ports` 请在 `create_host(context)` 闭包捕获）。
  - 如需右键菜单一键切到该页，加一个 `menu` 贡献，在命令里调用 `self.ports.chat.show_view(OWNER, "<view_id>", pet_slot=slot)`。
- **精确生命周期方法（四个均可选，但强烈建议实现）**：
  - `set_dark(self, dark: bool)`：工厂创建后会立即调用一次，之后深浅色切换时也会触发；Core 不会替自定义视图上色，请在这里切换自己的 QSS/配色。
  - `activate(self)`：用户切到本页或重新打开对话窗时调用（恢复轮询/刷新数据）。
  - `deactivate(self)`：用户切走或关闭对话窗时调用（**必须幂等**，立刻停定时器/暂停加载）。
  - `shutdown(self)`：关闭对话窗时释放资源（注意对话窗关闭只是隐藏，控件不会自动销毁）。
- **布局与 WebView 边界**：
  - 视图会被放进内缩 12px 的槽位，请勿尝试获取或 `reparent` 宿主窗口。
  - 若需要嵌入网页，请先用 `importlib.util.find_spec("PySide6.QtWebView")` 检测并在不可用时优雅降级提示；宿主**没有 `PySide6.QtWebEngine*`**，且 `QWebView` 依赖系统 WebView2、是原生子窗口（不受 Qt 圆角裁剪）。
- **生效提示**：新装或修改 `chat_view` 后，**必须重启桌宠**（对话窗视图清单在首次建窗时固定，仅点「重新加载扩展」不会刷新已建对话窗）。

"""
            + _FEATURE_INSTALL_STEPS
            + _USER_NEED_BLOCK
        ),
    ),
    ModPromptTemplate(
        key="window_game",
        label="独立弹窗工具 / 桌面小游戏（自建窗口）",
        summary=(
            "适合 2048、贪吃蛇、电子木鱼等桌面小游戏，或独立便签/画布类小工具，"
            "点击桌宠右键菜单弹出独立窗口。"
        ),
        placeholder=(
            "例如：做一个「电子木鱼」桌面小游戏，点桌宠右键打开一个精致小窗口，"
            "点击木鱼发出音效并飘出「功德+1」，自动保存总功德数，还能选浅色/深色皮肤……"
        ),
        keywords=("小游戏", "桌面游戏", "独立窗口", "自建窗口", "QDialog", "QMainWindow"),
        template=(
            _COMMON_HEADER
            + _FEATURE_CORE_RULES
            + """## 3. 本类型（独立弹窗工具 / 桌面小游戏）专项指引
- **窗口结构与惰性导入**：Core 不提供窗口端口；请把 `QDialog` / `QMainWindow` 写在单独模块（例如 `host/window.py`），在 GUI 线程的菜单命令里再惰性导入，确保 `runtime.py` 始终零 PySide6。
- **生命周期与防闪退**：
  - 在 `runtime` 上保存窗口对象引用（否则函数返回后会被 Python GC 立刻回收导致窗口一闪而逝）；显示时依次调用 `win.show()`、`win.raise_()`、`win.activateWindow()`。
  - 游戏循环或定时刷新用窗口自带的 `QTimer`（或 `ports.interaction.on_tick`），**窗口隐藏或关闭时务必停止定时器**并清理引用；`runtime.stop()` 必须兜底关闭窗口并停表。
  - 与桌宠同进程运行：绝不在主线程跑 `while True` 死循环或重计算，否则会卡死或带崩整只桌宠。
- **多宠与存档**：
  - 菜单命令接受 `slot=None`，可决定是全局共用一扇窗还是按 `slot` 一宠一窗。
  - 游戏进度、最高分或笔记内容用「临时文件 + `os.replace`」原子写入 `ports.storage.data_dir(OWNER)`，带 `schema_version`；损坏时安全兜底不崩。
  - 若需要跟桌宠联动（例如通关时让桌宠欢呼），用 `ports.presentation.for_slot(slot)` 触发 `say(...)` / `play_animation(...)` / `audio`。

"""
            + _FEATURE_INSTALL_STEPS
            + _USER_NEED_BLOCK
        ),
    ),
    ModPromptTemplate(
        key="ai_voice_screen",
        label="AI / 语音 / 屏幕与文件联动扩展",
        summary=(
            "让桌宠读你拖过来的文件、调用已配置的 AI 模型、用语音念出来，"
            "或响应点击/拖拽/看屏互动。"
        ),
        placeholder=(
            "例如：当我把 .txt 或 .md 文件拖到桌宠身上时，调用桌宠已配置的 AI 模型"
            "帮我总结成 3 条要点，输出到对话窗并用气泡提醒我看……"
        ),
        keywords=("AI 联动", "语音扩展", "拖拽文件", "屏幕联动", "interaction", "speech"),
        template=(
            _COMMON_HEADER
            + _FEATURE_CORE_RULES
            + """## 3. 本类型（AI / 语音 / 屏幕与文件联动）专项指引
- **可用联动端口（调用前均需判空）**：
  - **桌宠互动**：`ports.interaction.on_click(...)`、`on_drop(...)`（接收拖到桌宠上的文件）、`on_tick(...)`；停用时统一在 `stop()` 调用 `cancel_owner(OWNER)`。
  - **AI 与对话窗**：`ports.api`（调用用户已配置的 AI 服务）、`ports.chat`（`open/append/token/done/error/show_view`）、`ports.quick_chat`、`ports.memory`。
  - **语音播报**：`ports.speech`（`speak` 为异步推荐用法，`synthesize` 会阻塞必须放后台线程；`stop()` 里调 `speech.cancel_owner(OWNER)`）。
  - **屏幕能力**：`ports.screen`、`ports.screen_ask`（**注意：`screen_ask.on_ask/on_action` 回调运行在后台线程**，严禁在回调里直接操作 Qt 控件，回 UI 必须走 `ports.scheduler.call_later(0, fn)`）。
- **安全与隐私硬红线**：
  - 复用用户已在「设置 → API 与账户」配好的服务，不要要求用户把 API Key 写死在代码里。
  - 如扩展确需保存独立令牌/凭据，**只能写入 `ports.credentials`**，绝对不要存进 `config.json`、`feature-data` 明文文件或日志。
  - 所有网络请求、AI 生成、大文件解析和语音合成都放在后台线程执行，异常要捕获并向用户弹出可读中文提示（别静默失败，也别把整只桌宠带崩）。

"""
            + _FEATURE_INSTALL_STEPS
            + _USER_NEED_BLOCK
        ),
    ),
    ModPromptTemplate(
        key="character",
        label="自定义角色素材包（纯素材，无需写代码）",
        summary=(
            "把你准备好的 .webm 透明视频、.gif/.webp 动图或 WebP 精灵表"
            "整理成角色包，导入桌宠即可在「切换角色」里使用。"
        ),
        placeholder=(
            "例如：我有 8 个透明背景的 .webm 小猫动作视频（待机、走路、点一下、被拎起），"
            "想做成叫「橘猫」的新角色包，请帮我规划目录、写好 mod.json / manifest.json 并教我导入……"
        ),
        keywords=("角色包", "自制角色", "素材包", "content mod", "WebP", "精灵表", "body_box"),
        template=(
            _COMMON_HEADER
            + """## 2. petcore 角色素材包（content mod）硬性规范（必守）
1. **纯素材、零代码**：角色包 `kind` 必须为 `"content"`，**严禁在包内放置 `.py`、`.exe`、`.bat` 等可执行文件**（加载器会直接拒绝）。
2. **标准目录布局**：
   ```text
   character.<角色id>/
     mod.json
     videos/
       manifest.json          # 推荐：角色名、body_box、head_box、精灵表 clips
       move_strides.json      # 可选：每段走路/跑步动画的水平位移
       text_clips.json        # 可选：{"no_mirror": ["带文字不能镜像的动画名"]}
       idle/                  # 待机（必填，至少放 1 个动作）
       turn/                  # 转身（可选）
       move/                  # 移动/走路（可选）
       click/                 # 点击互动（可选）
       drag/                  # 拖拽拎起（可选）
       work/                  # 伴学/工作状态（可选）
       random/                # 随机休闲动作（可选）
   ```
3. **`mod.json` 最小示例**：
   ```json
   {
     "schema": 1,
     "kind": "content",
     "id": "character.mycat",
     "name": "My Cat",
     "name_zh": "我的小猫",
     "version": "1.0.0",
     "api_version": "1",
     "core_requires": ">=0.4.0,<1.0.0",
     "author": "you",
     "contents": [
       {
         "kind": "character",
         "id": "mycat",
         "path": "videos"
       }
     ]
   }
   ```
   - `id` 正则：`^[a-z0-9][a-z0-9._-]{0,127}$`，角色包习惯用 `character.<角色id>`。
   - **不要**往 `contents` 里塞 `sounds` / `themes` / `phrases` / `seasonal`（当前版本运行期只加载 `character` 块）。
4. **支持的动画格式与 `videos/manifest.json` 要点**：
   - 支持带透明通道的 `.webm`、`.gif`、单文件动图 `.webp`，以及 **WebP 精灵表**。
   - 推荐画布尺寸 `640×360`（脚底约在 `y=330`）；`videos/manifest.json` 示例：
     ```json
     {
       "name": "我的小猫",
       "body_box": [212, 60, 428, 330],
       "head_box": [185, 60, 436, 195]
     }
     ```
   - **`body_box` 很重要**：决定贴边、落位与边缘限制锚点，必须按真实可见轮廓（`alpha >= 128`）测量并左右镜像对称；不确定时先省略让系统退回整画布，或给我写一小段本地 Python 脚本自动测量。
   - 如果用 **WebP 精灵表**：在 `videos/manifest.json` 写 `clips`（`sheet`、`frame_w`、`frame_h`、`columns`、`rows`、`frame_count`、`fps`、`folder`），或按 `aboutme-pets` 规范配同名 `.json` 边车（`FrameWidth`/`FrameHeight`/`Columns`/`Rows`/`FrameCount`/`SampleFps`）。
   - 如果导入后发现角色默认朝向反了，提示我在 **设置 → 外观与交互 → 动画朝向** 里切换默认朝向即可，不需要重新导出视频。

## 3. 导入与生效步骤（请在回复末尾按我的真实路径写清）
- 方式 A（小白推荐，界面导入）：把 `character.<角色id>` 压缩成 `.zip`（保证 zip 内仅一层目录含 `mod.json`），在桌宠打开 **设置 → 扩展管理 → 导入扩展…**（若只有单个 `videos/` 也可在 **设置 → 多宠 → 角色素材包** 导入 WebP 精灵表）；导入后直接在桌宠右键 **切换角色** 即可使用（纯角色包**不需要**开启「允许功能扩展」）。
- 方式 B（命令行校验与安装）：
  ```powershell
  {cli_cmd} mods validate "<你的角色包目录>"
  {cli_cmd} mods install "<你的角色包目录>" --force --root "{data_root}"
  ```
- 如果动作没有出现或导入报错，让我查看 `{log_path}` 并将错误信息发给你。
"""
            + _USER_NEED_BLOCK
        ),
    ),
)

_BY_KEY: dict[str, ModPromptTemplate] = {item.key: item for item in MOD_PROMPT_TEMPLATES}

MOD_AI_PROMPT_KEYWORDS: tuple[str, ...] = tuple(
    dict.fromkeys(
        (
            "做 Mod",
            "自制 Mod",
            "制作扩展",
            "Mod 提示词",
            "前置提示词",
            "给 AI",
            "复制给 AI",
            "小白",
            "功能扩展",
            "角色包",
            "chat_view",
            *(kw for item in MOD_PROMPT_TEMPLATES for kw in item.keywords),
        )
    )
)


def get_mod_prompt_template(key: str) -> ModPromptTemplate:
    """按类型键取模板；未知键回落到首个通用模板。"""
    return _BY_KEY.get(str(key or "").strip(), MOD_PROMPT_TEMPLATES[0])


def _resolve_program_dir(
    program_dir: Path | str | None = None,
    *,
    frozen: bool | None = None,
) -> str:
    if program_dir is not None and str(program_dir).strip():
        return str(program_dir)
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else bool(frozen)
    if is_frozen:
        return str(Path(sys.executable).resolve().parent)
    try:
        return str(paths.repo_root())
    except Exception:  # noqa: BLE001 - 非源码目录运行回退到工作目录
        return str(Path.cwd())


def _resolve_cli_cmd(program_dir: str, *, frozen: bool | None = None) -> str:
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else bool(frozen)
    if is_frozen:
        exe_name = "dsh-pet-core.exe" if sys.platform == "win32" else "dsh-pet-core"
        return f'"{Path(program_dir) / exe_name}"'
    return "python -m petcore"


def render_mod_prompt(
    template_key: str,
    *,
    data_root: Path | str,
    user_requirement: str = "",
    program_dir: Path | str | None = None,
    frozen: bool | None = None,
) -> str:
    """渲染指定类型的 Mod 前置提示词，自动注入真实路径与用户需求。

    使用 ``str.replace`` 而不是 ``str.format``，避免 JSON 示例或用户输入中的
    花括号 ``{...}`` 触发格式化异常。
    """
    tpl = get_mod_prompt_template(template_key)
    root = Path(str(data_root))
    prog = _resolve_program_dir(program_dir, frozen=frozen)
    cli_cmd = _resolve_cli_cmd(prog, frozen=frozen)
    req_text = str(user_requirement or "").strip()
    if not req_text:
        req_text = (
            f"【请在这里用大白话描述你想做的 Mod 功能】\n"
            f"（参考写法：{tpl.placeholder}）"
        )
    text = tpl.template
    for placeholder, value in (
        ("{program_dir}", prog),
        ("{data_root}", str(root)),
        ("{mods_dir}", str(root / "mods")),
        ("{log_path}", str(root / "logs" / "petcore.log")),
        ("{cli_cmd}", cli_cmd),
        ("{user_requirement}", req_text),
    ):
        text = text.replace(placeholder, value)
    return text


__all__ = [
    "MOD_AI_PROMPT_KEYWORDS",
    "MOD_PROMPT_TEMPLATES",
    "ModPromptTemplate",
    "get_mod_prompt_template",
    "render_mod_prompt",
]
