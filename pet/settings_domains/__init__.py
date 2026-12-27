# -*- coding: utf-8 -*-
"""设置页各能力域的装配体（4.5.0 C 线第一刀）。

``pet/modern_settings_dialog.py`` 同时装着「对话框骨架」与「11 个能力域的行装配」：
骨架部分是域导航（``SETTINGS_DOMAIN_NAV`` → 侧栏 + ``QStackedWidget``）、搜索索引
与命中遍历、保存链（``_write_config``）、关闭闸门（``closeEvent`` / ``reject`` /
``_save_before_close``）；域装配部分则是「这个域由哪些组、按什么顺序、哪些模块
未激活时不挂出」。两类职责的改动理由完全不同（交互骨架 vs 设置归属），却挤在
同一个文件里。

本包按**域**收装配体，与既有的每域模块（``settings_interaction`` /
``settings_features`` / ``settings_file_interpret`` / ``settings_music`` …）同一口径：
行的构造与页的装配都在域模块里，``modern_settings_dialog`` 只留接线。

**接线契约**（首刀 ``ai.py``，后续域照此办理）：

- 域模块**不复制**骨架的认领逻辑：``claim`` / ``claim_prefix`` / ``page_content``
  三个闭包由骨架原样传进来。原因是它们读的是骨架本地的 ``all_rows`` 快照与
  ``claimed`` 集合（``_retained_rows`` 持有防 GC、认领结果决定谁进「待分类（开发期）」
  与保存链），在域模块里重建一份就是第二份真值。
- 调用点在 ``_rebuild_domain_navigation`` 里的**位置不变**：认领顺序决定行身份，
  搬移不改顺序，所以行的认领结果逐行相同。
- 域模块只读宿主的公开属性（``dialog.ai_page`` 等）与 ``feature_activation`` 的
  ``is_active``；不碰侧栏、页面栈、搜索索引与写盘。
- **no-chat 变体**：本包不许在模块顶层 import ``pet.chat``（与
  ``test_architecture.test_modern_settings_dialog_no_top_level_chat_import``
  同一条纪律——纯桌宠版打包 excludes ``pet.chat``，顶层导入会让设置界面打不开）。

**已搬的域**：``ai.py``（首刀，「AI 与对话」）；``deskpet.py``（第二刀，「桌宠」：
显示与音乐 / 动作与碰撞 / 角色与素材三张页内标签）与 ``menu.py``（第二刀，「菜单」：
菜单编排 / 快捷启动 / 外观）。后两者是**原地替换**——骨架里那一块换成一行委派，
认领顺序与页面栈接线位置逐字未动，``modern_settings_dialog.py`` 因此从
2694/2694（余量 0）降到 2621/2671（余量 50）。

**未搬的（留给后续刀）**：``page_content`` 闭包本身、``claim`` / ``claim_prefix``、
以及「常规 / 互动 / 桌面组件 / 自动化与联动 / 语音 / 文件识别 / 功能 / 更新」其余
八个域的装配块仍在骨架里。

**非域模块**：``island_icon.py`` 不是域装配体，而是**一行控件**的口径模块——灵动岛
「图标」下拉的项清单、未列项取值（``img:`` / 裸路径）以「自定义图片（当前设置）」合成项
入表并原样写回的语义（issue #400：骨架的保存链曾把手写的路径冲成 ``auto``，下拉也
一直显示成 ``auto``）。放在本包是因为它与域模块
同一层（设置页投影、只读宿主公开属性），骨架只留 ``build_select`` 一行接线与
``.value()`` 一行回写。
"""
