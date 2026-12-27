# 4.5.0 issue #367 / #370：气泡独立鼠标穿透 + 经典聊天窗角色别名

> **基线**：当前 `D:/dsh-pet-wt-main` 工作树（含 4.5 收口批）
> **日期**：2026-10-31　**分支**：`main`（本批不提交）
> **范围**：#367 气泡鼠标穿透（Windows `WS_EX_TRANSPARENT`）与 #370 经典窗读取角色别名

## 一、修改文件说明

| 文件 | 增/删（相对基线） | 改了什么 / 为什么 |
|---|---:|---|
| `pet/bubble_click_through.py` | 新增 64 行 | 气泡穿透的**唯一注入缝**：读全局键、`getattr` 守卫、异常只落 debug；零 Qt、零系统调用、零线程。两个宿主不再各写一份判据 |
| `pet/speech_bubble.py` | +318/−9 | `set_click_through` / `native_click_through` / `click_through_supported`；透传 `platform_win._set_windows_click_through`（复用既有 `WS_EX_TRANSPARENT`，不新增 Win32 代码）；`showEvent` 重放扩展样式位；交互气泡期间强制撤位、收起后恢复；捕获子模式不冒充穿透 |
| `pet/config.py` | +137/−20（本工作树含前批） | 新增全局键 `bubble_click_through`，默认 **False**；reload 白名单、`_bool_or_default` 归一、`set()` 归一；不進 `PER_PET_SETTING_KEYS`（窗口级能力只有一份真值） |
| `pet/settings_pet_controls.py` | +87/−16（含前批） | `BUBBLE_CLICK_THROUGH_HINT`、`bubble_click_through_check` 控件、非 Windows 置灰并可读说明；保存写回拆成 `write_bubble_click_through(host)`，避免再给 `modern_settings_dialog.py` 加行 |
| `pet/settings_interaction.py` | +51/−21（含前批） | 在「点击与音效 → 点击反馈」组「鼠标穿透」下面加一行「气泡鼠标穿透」；说明写清默认关、关着会吃掉点击、只有 Windows 生效 |
| `pet/overlay_shell.py` | 6777 行（6766 → +11，预算 6782） | 只负责"抬哪只气泡"：由 `bubble_click_through.apply_to_bubble()` 在 4 个绑定/重建点注入，并在窗口能力刷新时对全部气泡重放一次。**没有**抬预算 |
| `pet/window.py` | −3 | legacy 窗的构造与设置刷新改调同一个 `bubble_click_through.apply_to_bubble()` |
| `pet/modern_settings_dialog.py` | **2690 行 / 预算 2690**（+1） | 保存链只加一行调用本批职责函数；没有抬预算 |
| `pet/chat/legacy_widgets.py` | +28/−8 | #370：`character_name = config.character_alias(...) or manifest name or id`，头像首字母、标题和已在屏消息气泡统一使用别名；modern 窗取法不变 |
| 测试 | 新增 `tests/test_bubble_click_through.py`、`tests/test_chat_legacy_alias.py` | #367 覆盖关/开两档、交互气泡撤位恢复、捕获子模式、原生位真值、两个宿主；#370 覆盖别名同时作用于头像与标题、manifest 缺省与 modern 不回归 |

**预算处理**：构建代理曾把 `MODERN_SETTINGS_DIALOG_PY_LINE_BUDGET` 抬到 2700、`OVERLAY_SHELL_PY_LINE_BUDGET` 抬到 6808。主线不接受这条路径，已恢复 2690 / 6782，
把穿透注入移进 `pet/bubble_click_through.py`、把设置写回移进 `settings_pet_controls.write_bubble_click_through()`；
当前 `overlay_shell.py` **6777/6782**、`modern_settings_dialog.py` **2690/2690**，没有压行或删注释。

## 二、性能分析

Windows 11 / Py3.13.7 / 真窗口探针（`.scratch/i367-370-probe/bench-windows.txt`，本机 n 见脚本）：

- 同值重复 `set_click_through(True)`：中位 **0.70 µs**，不产生系统调用；
- 一次真正翻转扩展样式位：中位 **21.80 µs**（只在档位变化或 `showEvent` 重放时发生）；
- overlay 注入一次（气泡已存在、同值）：**0.90 µs**；
- 交互气泡进入/退出：进入主瓶在既有 UI 链里，退出本批新增部分 **8.3 µs**；
- #370：`config.character_alias` **0.20 µs**；经典窗 60 条消息重跑主题 **+32.8 µs**（只改显示名，不重排消息）；
- 线程 before/after **2/2**，本批零新增常驻线程/定时器/网络/磁盘。

默认关：`wanted()` 读不到键即 False，气泡 setter 发现与现状相同直接早退，**一次系统调用都不发生**。

## 三、实机运行记录

### 3.1 Windows 原生位 + 命中测试（主线合并后重跑）

```json
{
  "platform": "windows",
  "supported": true,
  "exstyle_default": "0x8080088",
  "transparent_default": false,
  "hit_default_is_bubble": true,
  "exstyle_enabled": "0x80800a8",
  "transparent_enabled": true,
  "hit_enabled_is_bubble": false,
  "native_click_through": true,
  "transparent_interactive": false,
  "hit_interactive_is_bubble": true,
  "transparent_after_dismiss": true
}
```

读法：默认关时气泡吃掉点击（命中自己）；开启后扩展样式位出现 `0x20`，`WindowFromPoint`
落到下层窗口；交互气泡（有按钮）期间该位被撤掉、命中回到气泡，按钮点得到。

### 3.2 单测

```
QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
  tests/test_bubble_click_through.py tests/test_chat_legacy_alias.py \
  tests/test_config_schema.py tests/test_settings_interaction_tabs.py \
  tests/test_settings_ia_first_cut.py tests/test_desktop_pet_features.py \
  tests/test_assistant_defaults.py tests/test_architecture.py
258 passed in 85.53s
```

`ruff check pet/ tests/` 全绿；`git diff --check` exit 0。

**未做 / 未验证**：非 Windows 平台只测"记住偏好但不生效、控件置灰"，没有真机；没有真人鼠标观感录制；
`screenshot` 只用于验证设置行位置，未将"点击穿透"视觉化（它是命中测试，不可见）。
