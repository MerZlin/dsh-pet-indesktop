# -*- coding: utf-8 -*-
"""架构红线断言（结构线纪律的机器化）。

三条红线，红了就是架构倒退，不许靠改测试放行：
1. 依赖方向：纯逻辑层（collision/physics）不依赖 Qt；
   decode_fanout 不反向依赖 window/webm_clip（钩子经 movie 属性注入）。
2. 私有面冻结：PetWindow 私有成员（win._xxx）只许 window.py 自身访问；
   app.py / agent_link.py / context_menus/ 再出现即为违规（S2 已清零，防回潮）。
3. window.py 行数预算只下调。新职责按 docs/WINDOW_PY_SPLIT_GUIDE.md
   进入归属模块，窗口只保留编排。
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

PET_DIR = Path(__file__).resolve().parents[1] / "pet"

# window.py 行数预算：合并上游 v4.1.0 后实测 4229，留 ~1.7% 余量。
# 拆分控制器时本预算应随之下调。
# 2026-09-04 上调到 4330（流畅度批次：刷新率自适应节拍、PreciseTimer、
# DPR 兜底轮询限频、perfstats 帧间隔看门狗；均有实测数据支撑）。
# 2026-09-05 上调到 4345（批11-B1：ffmpeg 圈边界定期回收——窗口层把
# ffmpeg_recycle_minutes 经 _push_recycle 推送给播放 clip（_switch /
# _fallback_playable_idle / 拖拽重启 / refresh_pet_settings 四处对齐），
# 复审 P1-2 要求运行期可刷新。注：此前的注释日期「2026-11」为笔误）。
# 2026-09-05 上调到 4352（批12：_switch 切走成功时清旧 clip 显示槽——
# A1 修复的窗口权威侧，+6 行含注释；clip 侧清槽 API 在 webm_clip.py）。
# 2026-09-05 上调到 4360（批12 复审 N1：_on_clip_finished 对弃播 clip
# 在结束标记消费点补清显示槽，+6 行含注释）。
# 2026-09-05 上调到 4367（频闪修复：Windows 穿透改原生 WS_EX_TRANSPARENT
# 样式位、不再 setWindowFlag 重建窗口 +4 行含注释；hideEvent 补 [VIS] 观测
# +1 行。详见 _plan/current/memory/REVIEW_flicker_glm53.md）。
# 2026-09-05 批5.3 合入：删 broker 首个 idle 延迟与轮询（净 -44 行），
# 频闪修复保留（+5），合并后实测 4261 行，预算按实测 +50 行余量收紧。
# 2026-09-06 黄金回旋 + 边缘探头：窗口仅保留薄钩子（绘制/mask/命中/拖拽/
# 点击/隐藏冻结/动画约束），控制器实现在 golden_spin.py / edge_probe.py /
# window_optional_services.py；window.py 净增约 47 行、实测 4333，
# 预算上调到 4340（+7 余量，理由见本注释）。
# 2026-09-07 上调到 4350（探头/回旋第四批微调：go_default_corner 在回到右下角前
# 取消激活中的边缘探头会话，防止宠物斜着出现在右下角；实测 4350）。
# 2026-09-08 上调到 4352：合入识屏自我识别 pet_name 传递（+4）与死键清理（-2），
# 实测 4352。window.py 分块拆分仍是待办，拆分前预算只随实测校准。
# 2026-09-08 上调到 4358：批 D 彩蛋（边缘探头被击飞时飞行中整帧旋转跟随速度方向）——
# window.py 仅保留薄钩子（_tick_throw_physics 调 throw_egg.update、_stop_physics 调
# throw_egg.end），控制器实现在 throw_egg.py；实测 4358。
# 2026-09-08 上调到 4369：批 G——change_scale 子肥鱼置位 user_customized（+4）、
# showEvent 启动即登记 runtime 标记（+7，含 try 兜底，修「退出子肥鱼」漏清未
# 拖动过的小肥鱼），实测 4369。
# 2026-09-11 上调到 4373：合入 origin/main（PR76 事件层合并同步）后实测 4373。
# 增量来自上游侧在 window.py 的气泡/告警触点调整（speech_bubble 拆出
# speech_bubble_text 后本文件仅保留薄调用）；window.py 分块拆分仍是待办，
# 拆分前预算只随实测校准，不靠压缩行宽硬塞。
# 2026-09-11 再上调到 4385：klxxya 的两处修复落地（#102 把「启动即同步可选服务」
# 的根因写在调用点注释里，+5 行；#101 在 _try_move 入口加探头会话位移闸门并补
# 注释，+7 行）。按维护者约定，klxxya 的修复可越过本红线：两处都是行为修复所必需
# 的守卫/注释，挪出 window.py 会切断控制流；拆分待办不变，预算只随实测校准。
# 2026-09-12 再上调到 4420：弹射卡顿修复批（实测 4411）——_on_anim_ended 飞行
# 循环/低速暖掷骰守卫、_enter_physics_mode 起飞预热与降速即时过渡、
# _stop_physics 落地回待机（实机卡顿定案：观测 26 次 >100ms 卡顿中 19 次为
# GUI 冷解码首帧）。全部是窗口生命周期内联守卫，拆控制器会切断与
# _switch/_pending_switch/回收推送的共享状态流；拆分待办不变。
# 2026-09-12 再上调到 4425：#109 探头/头槌体验三连修 + 气泡分页避头尾在同一批落地
# （window.py +13，实测 4425）。前者是探头旋转保持/软撞位移旁路/鱼头空中低速跟随的
# 内联守卫，与 #108 同属窗口生命周期共享状态，拆出去会切断 _enter_physics_mode 与
# 碰撞回写链；按维护者约定 klxxya 的修复可越过本红线，预算仍只随实测校准。
# 2026-09-12 再上调到 4429：#111 Windows 关机/注销 ffmpeg 0xc0000142 修复
# （window.py +4，实测 4429）——_pause_activity/_resume_activity 各加一句
# 「_closing 已置位则 return」守卫，防止会话结束后仍有路径触碰/复活 reader。
# 两处都是 3 行内联守卫，拆出去会切断 _pause_activity 与 _closing 共享状态流
# （更关键的是顺序语义：match_shutdown 必须**先**暂停再置 _closing，见
# pet/window_optional_services.py）；拆分待办不变，预算仍只随实测校准。
# 2026-09-13 再上调到 4478：肥鱼互撞卡顿修复批（window.py 净 +49，实测 4478）——
# _warm_landing_idles 从 GUI 线程同步 ffmpeg 首帧解码改为 daemon 线程预热
# （实测定案：碰撞风暴下每次撞飞堵 GUI ~100ms，看门狗连续抓 200ms+ 卡顿），
# 起飞/落地 pin-unpin 保护落地首帧不在飞行窗口被预热浪涌逐出（8MB 预算不动，
# 常驻内存零增长），增量行数几乎全是线程安全性/实机教训注释；这些守卫与
# _enter_physics_mode/_stop_physics 共享窗口状态流，拆控制器反而切断调用链，
# 按约定只校准预算。
# 2026-09-15 再上调到 4507：issue #98「点击桌宠导致全局复制粘贴失效」修复
# （window.py +29，实测 4507）——新增 _apply_windows_no_activate() 在 showEvent
# 置位 WS_EX_NOACTIVATE，使点击桌宠不再夺走前台/键盘焦点。原生样式操作本体放在
# pet/platform_win.py（+23，与 _set_windows_click_through 同处），window.py 侧只留
# 一个带完整实机取证说明的委托方法：它必须留在 PetWindow 上（showEvent 是唯一
# 可靠的"原生窗口已就绪/可能被重建"注入点，拆到独立模块反而会产生跨模块的
# 窗口生命周期耦合）。按约定只校准预算，不为达标压行。
# 2026-09-18 合并 #140 时按实测校准到 4605：#140 的碰撞稳定边界缓存（字段/切换复原/
# 素材替换作废/缩放清空）与 main 已含的 #137 Linux 贴边绘制补偿（虚拟位置 + 稳定
# 身体框）**叠加**后实测 4605——两边各自的预算都低于合并结果，是「红线是组合性质」
# 的又一实例（docs/PR-MERGE-LESSONS-2026-09-12.md 教训 2）。按文件约定只随实测校准，
# 不为达标压行/合并语句。
# 2026-09-19 上调到 4616：新增「气泡文字大小」（bubble_text_scale）注入——两处
# 配置读取（__init__ / _refresh_pet_settings 各 4 行：读配置 + getattr 守卫 +
# 调 set_text_scale）共 +11。getattr 守卫是必要的：测试替身（_BubbleStub 等）
# 不实现 set_text_scale，直接调用会把无关用例打红。缩放逻辑本身在
# pet/speech_bubble.py（该文件无行数预算）。按文件约定只随实测校准。
# 2026-09-20 上调到 4629：gap 池过滤双分类移动素材（+3：注释），修复
# _play_roll 移动分支被 gap 步触发的意外位移。实测 4629。
# 2026-09-20 上调到 4632：delete_when_idle 轮询定时器绑定 menu context（+3：
# 注释），窗口/菜单销毁后不再访问已删 C++ 对象。与 move-sync-facing 的 4629
# 叠加，组合实测 4632（docs/PR-MERGE-LESSONS-2026-09-12.md 教训 2 又一实例）。
# 2026-09-22 上调到 4635：崩溃消融回退（_rebuild_frame 零拷贝直取改回
# currentPixmap().toImage() 私有深拷贝，切断 窗口↔显示槽↔首帧缓存 别名面，
# Qt6Gui QRasterPaintEngine 三连崩排查，见 .scratch/single-overlay-window/
# HANDOFF.md 崩溃案），注释 +2 + currentPixmap→toImage 两行替代原一行直取（+3）。实测 4635。
# 2026-09-23 上调到 4638：rebase 合入上游 a7489ae（fix(self-talk): 点击自言自语
# 与周期气泡解耦 + 恢复点击侧设置可见，window.py +4/-1）。与本分支各修复无
# 组合冲突，叠加实测 4638（docs/PR-MERGE-LESSONS-2026-09-12.md 教训 2 常规校准）。
# 2026-09-23 上调到 4648：合入前评审修复——A1 冷 meta 闸门（_try_move 加
# duration 退化值守卫 + 注释，+9）与 A2 飞行加速按用户「播放速率」复合
# （表达式改写 + getattr 防御测试替身，+2）。净增为守卫与注释，未拆控制器
# （守卫必须贴着 _try_move 的建计划点才有效），按预算规则校准。实测 4648。
# 2026-09-23 上调到 4671：本批两个用户可见缺陷的窗口侧接线（+23/-0）——
# ① issue #186 多屏拖拽/抛掷：活动区域快照的取用与释放（__init__、拖拽起点、
#    _enter_physics_mode、_stop_physics、普通拖拽松手各一处；几何判定/钳制/抛掷
#    边界全在 pet/window_placement.py，物理 tick 里只读快照）；
# ② 托盘图标可用性：frame_ready 一次性信号（声明 + 首帧标志 + _rebuild_frame
#    里发一次；发射点用 getattr 兜底，兼容只挂载 _rebuild_frame 的假窗口）。
# 两处都必须贴着自己的控制流（拖拽/物理入口、帧构建尾部），拆控制器等于把同一条
# 时序切断；按预算规则校准到实测值，不为达标压行。实测 4671。
# 旧债裁决 #8：播放器生命周期迁入 window_playback.py。窗口实测 4220，
# 留 50 行余量，预算自 4671 下调到 4270，此后只许下调。
WINDOW_PY_LINE_BUDGET = 4270

# modern_settings_dialog.py 行数预算：按结构线拆分后实测 1857 行（拆分前 4811 行）。
# 主对话框 ModernSettingsDialog + 对话框装配/配置写回 + 为 pet/ 与 tests/ 保留的
# re-export 留守本文件；控件库 / 菜单布局编辑器 / AI 设置页 / 主题 QSS 已分别拆至
# settings_widgets / settings_menu_layout_editor / chat/ai_settings_page /
# settings_theme_qss。预算随实测校准（早期口径为「实测 + 50 行余量」，2026-09-17
# 起按实测值锁定，见下方逐次记录）；再往上帝类里塞新页面时只许降不涨。
# 2026-09-05 建立（perf/memory-footprint 拆分批）。
# 2026-09-06 上调到 1992：合入上游 main（PR73）带来动画预热开关等 +85 行
# （实测 1942），预算随实测校准。
# 2026-09-08 上调到 1996：新增「随桌宠启动 dsh 服务」开关行（+4，实测 1996）。
# 2026-09-08 上调到 2000：批 C 落种占位语义在保存路径加 user_customized 置位（+4，实测 2000）。
# 2026-09-08 上调到 2009：批 E 清除子肥鱼走 shell 已接线回调（+9，实测 2009）——
# _on_clear_spawned_pets 优先调 win.on_clear_spawned_pets（自带确认框与进程内
# 子窗前置于关闭），拿不到回调时回退原有确认+直接清理；按文件约定校准预算，
# 不为达标压缩行宽/合并语句。
# 2026-09-08 上调到 2018：批 G——「退出子肥鱼」按钮对子肥鱼禁用（+5）+
# _on_clear_spawned_pets 加 instance_id 双保险（+5，含注释折行），实测 2018。
# 2026-09-15 上调到 2270：语音报时设置页接入（页面实例化/SettingRow 收集/
# _write_config 写回/试听透传回调）与两开关、音色下拉改造，实测 2255；
# 按文件约定预算只随实测校准，不为达标压缩行宽/合并语句；拆分仍是待办。
# 2026-09-16 上调到 2300：合并上游展开式格式（当时整块 SettingsSection 从
# 紧凑单行改为 Black 风格展开，仅格式就 +100 行以上）叠加「音乐关联」分组
# （3 行 SettingRow）+「消费统计」一级分组，实测 2300；按文件约定预算只随
# 实测校准，不为达标压缩行宽/合并语句；拆分仍是待办。
# 本文件拆分仍是待办，拆分前预算只随实测校准。
# 2026-09-16 上调到 2300：#128「歌词/消费统计/音乐菜单」接入设置页，实测 2300。
# 2026-09-16 再上调到 2311：#127 节日提醒设置页（+11）与 #128 叠加后实测 2311——
# 这正是「红线是组合性质」：两个 PR 各自合并时 CI 都绿，合到一起才越线
# （见 docs/PR-MERGE-LESSONS-2026-09-12.md 教训 2）。按文件约定只随实测校准，
# 不为达标压缩行宽/合并语句；拆分仍是待办。
# 2026-09-17 上调到 2327：新增「语音」总域，并按主人定稿口径只收鱼开口说话
# （TTS）类设置——语音报时整组 12 行 + 节日提醒 12 行（原「自动化与联动」域，带
# speak/TTS 播报能力）；音效类回各自功能分组：点击音效 4 行回「互动 · 点击反馈」
# （click_ 前缀整组认领，与 HEAD 行为一致）、碰撞音效 2 行回「桌宠」碰撞组，Agent 提示音效
# （agent_sound_*）留在 Agent 联动折叠框内。实测 2327；按文件约定只随实测校准，
# 不为达标压缩行宽/合并语句；拆分仍是待办。
# 2026-09-17 上调到 2341：灵动岛图标下拉框新增「鱼本体头像（推荐）」项，原 10 个
# emoji 选项标签改中文（data 仍是 emoji）——设置页自己渲染 emoji 也会付同一笔
# DirectWrite 彩色字体栈税额（约 33MB）；标签逐项成对写，实测 2341。
# 2026-09-17 上调到 2371：设置页进程隔离（standalone）——__init__ 的 standalone
# 形参/属性、末尾接线 install_standalone_hooks、move_away_from_pet 的 runtime
# 避让分支、_on_voice_chime_preview 的本地试听分支、_write_config 注释共 +30；
# 试听/避让/节日演示的实现全在 pet/settings_standalone.py，本文件仍只做接线；
# 按文件约定预算只随实测校准，不为达标压缩行宽/合并语句；拆分仍是待办。
# 2026-09-19 上调到 2393：两批设置改动**组合**后的实测值——拖文件解读新增
# 「文件识别」域（对话框只做接线，实现全在 pet/settings_file_interpret.py）与灵动岛
# 「隐藏时对话气泡」开关（控件 +2、SettingRow +6、_write_config 回写 +1）各自
# 只按自己那批校准（2384 / 2380），合起来才是 2393：单个 PR 都不越线、只有两者
# 同时进才红——又一次「红线是组合性质」的实例（PR-MERGE-LESSONS 第 2 条），
# 故按文件约定只随实测校准，不为达标压缩行宽/合并语句；拆分仍是待办。
# 2026-09-19 上调到 2401：新增「气泡文字大小」设置行（bubble_text_scale，+8）——
# 3 行 SettingRow 展开式写法（6 行）+ _write_config 回写 1 行 + 布局编排认领 1 行；
# 控件本体落在 pet/settings_pet_controls.py（与既有的「配图大小」同处），
# 缩放实现全在 pet/speech_bubble*.py。按文件约定只随实测校准，不为达标压行。
# 2026-09-22 上调到 2419：点击台词朗读 / 台词自动预缓存 / 配图概率共 3 个 SettingRow
# 接入「互动」域已存在的两组（点击反馈 + 自言自语），逐项为 SettingRow 展开式写法、
# 随组显隐名单、归属 claim、_write_config 写回，实测 2419；控件本体落在
# pet/settings_pet_controls.py，朗读/预缓存实现全在 pet/self_talk_voice.py 与
# pet/window_alerts.py。同页同组连续加控件，拆出来只会把这组设置割成两半；
# 按文件约定只随实测校准，不为达标压行。设置页拆分仍是待办。
# 2026-09-22 上调到 2436：点击侧显隐解耦（+17）——点击自言自语不再依附周期气泡
# 总开关，因此点击侧另立一个 _update_click_self_talk_controls（含函数 docstring 与
# 两处接线），实测 2436。这是可用性修复（原实现让新开关在默认配置下整组隐藏），
# 不是新功能；分页/拆分后预算会随实测下调（见「互动」域分页改造）。按文件约定
# 只随实测校准，不为达标压行。
# 2026-09-22 上调到 2441：**组合越线**——#176（点击侧显隐解耦，2436）与
# #177（音乐播放器路径接线的 +5）各自合并时都在预算内，合到一起才越线，
# 又一次「红线是组合性质」的实例（docs/PR-MERGE-LESSONS-2026-09-12.md 教训 2）。
# 实测 2441；随后即由「互动」域分页 + 抽 pet/settings_interaction.py 大幅下调，
# 故这里只做一次性校准，不为达标压行。
# 2026-09-22 **下调到 2347**：兑现上一条的承诺——「互动」域整页搬进
# pet/settings_interaction.py（页内任务标签「点击与音效 / 自言自语」），
# 本文件净减 94 行（2441 → 2347）。这是本文件第一次**因拆分而下调**预算：
# 靠搬代码而不是压行宽解决预算，正是预算作为「绊线」的预期用法。
# 2026-09-23 上调到 2357：纯桌宠版岛隐藏死锁修复——新增
# _chat_feature_available() 构建变体判定助手（+12）并将「隐藏时对话气泡」
# SettingRow 改为按构建变体条件收录（净 +3，注释另计）：无 pet.chat 的
# 打包变体不再展示该死路开关（运行时回退在 pet/dynamic_island.py 的
# chat_available）。实测 2357；按文件约定只随实测校准，不为达标压行。
# 2026-09-23 上调到 2377：4.2c 后段 D12「一键退出子肥鱼」按拓扑分流（+20）——
# overlay 拓扑下子肥鱼是进程内 sprite，跨进程 taskkill 回退（child_pet_cleanup）
# 找不到目标、按钮静默失效，改为写指令文件由主进程消费；legacy 回退逐行不变。
# 拓扑判定/写指令/校验的实现全在零 Qt 的 pet/overlay_settings_command.py，
# 本文件只做一次分支与身份回填（slot_from_instance_id）。
# 2026-09-24 上调到 2391：合入上游更新页接线（更新页主体在 pet/update_settings.py）。
# 实测 2391；按文件约定只随实测校准，不为达标压行（拆分仍是待办）。
# 2026-09-27 上调到 2393：overlay 文案如实（省电模式 hint 改调 settings_pet_controls、
# 窗口级键「对所有桌宠生效」标注接线 +2 行）。
# 2026-10-06 上调到 2403：清空陪伴记忆按 clear() 返回值如实提示（失败弹告警而不是
# 一律「已清空」）+10 行；实测 2403，按文件约定只随实测校准（拆分仍是待办）。
# 2026-10-06 上调到 2408：SMTC 工单「视频被当歌曲」新增设置行「浏览器媒体会话
# 参与歌词」（行构造 1 行 + 保存回写 4 行，控件本体在 settings_pet_controls，
# 「音乐关联」域 claim 同步登记）。实测 2408；按文件约定只随实测校准，不为达标
# 压行（拆分仍是待办）。
# 2026-10-06 回调到 2407：该设置行改为 settings_music.browser_media_rows（受
# 平台条件约束、并入既有的 `] + settings_music.browser_media_rows(self),` 一行），
# 本文件净 −1 行（保存回写 4 行仍在）。实测 2407。
# 2026-10-06 仍为 2407（「恢复默认设置」入口，issue #220）：本文件只加接线——
# import 1 行 + 侧栏按钮构造 3 行 + `_close_after_external_write` 方法 7 行
# （关窗但跳过整表写回，flag 语义留在对话框内），确认框/重置实现全在
# pet/settings_reset_defaults.py。实测恰为 2407（= 当前预算，零余量）：本次不再
# 上调，按文件约定"只随实测校准"；若与其它在飞分支叠加越线，按先例带日期注释校准。
# 2026-10-07 上调到 2415（夜间整合分支：#220 恢复默认设置 +13、#219 静止放手下落
# +4、harness 自启 service 目标下拉项与宽度自适应净 +6，三分支同文件叠加）。
# 实测 2415；按文件约定只随实测校准（拆分仍是待办）。
# 2026-10-08 回调到 2423（#208+#209+#172 叠加后，#228 歌词批次把「浏览器媒体
# 会话参与歌词」的 4 行写回搬进 settings_music.save_source_settings 换成 1 行、
# 并入 foobar2000 歌词两行——净 −3）：免打扰 4 行 / 天气 2 行 / 网络信息 5 行，
# 实现分别在 pet/settings_quiet.py / settings_weather.py / settings_network.py /
# settings_music.py。实测 2423；按文件约定只随实测校准（拆分仍是待办）。
# 2026-10-08 再调到 2426（#172 对齐：菜单入口改运行时置灰——CONTEXT.md 的
# Runtime Disabled）：编排器状态列随开关显示「已停用」——`_sync_menu_action_states`
# +2 行（读开关）与开关接线 +1 行。实测 2426。
# 2026-10-07 上调到 2470（设置页信息架构第一刀，+44）：常规域「启动项（高级）」+
# 桌宠域「播放器路径与标题格式（高级）」两条高级组装配、桌面组件域把探测间隔拆进
# 「网络延迟检测（高级）」（含"全行被依赖隐藏的组整组收起"的 3 行）、_search_settings
# 补 `SettingsSection(advanced=True)` 自动展开分支与「命中行被前置开关隐藏」的说明
# 助手，另含 harness 自启目标与静止放手下落两处定稿文案（净行数含注释折行）。
# 2026-10-08 上调到 2495（设置页信息架构第二刀，+17）：桌宠域拆成两个页内标签
# （显示与音乐 / 动作与碰撞），两个 addTab 的装配骨架 + 任务口径注释；组定义行一字
# 未改（只是搬到各自标签的 page_content 里）。实测 2487。
# 2026-10-08 设置页第五刀（按区直找）批 1：恢复被域装配压平的旧页子分区（主动识屏
# 15 行拆 4 组、语音报时 / 节日提醒各 12 行拆 3 组；行键表 20 行）+「自动化与联动」
# 顶层改按下表顺序（删掉 15 行 insertWidget 倒插逻辑）+ page_content 支持已构造好的
# QWidget，实测 2495（= 第二刀的预算值，未上调）。
# 2026-10-08 上调到 2497（同刀批 2）：页内分区跳转条与组描述的接线——import 1 行 +
# 域装配末尾 `settings_page_guide.install(self)` 及其注释 2 行；主体（跳转条、流式
# 布局、SECTION_GUIDE 描述表）全在 pet/settings_page_guide.py，本文件只做接线。
# 2026-10-09 上调到 2501（bug 狩猎修复批，两批叠加）：即时音效开关的 reload 防陈旧
# 快照守卫（+7，B04）+ 子宠页读写路由的配置入口一行与 harness 置灰摘除（+3，F2）。
# 2026-10-14 上调到 2505（TTS provider 化）：语音报时与节日提醒不再按「一组行」收进
# 「语音」域（页面容器会散架、分组标题会丢），改由各自页面自建卡片交给本域——域装配
# 处多出一层容器、两次行序刷新与搜索折叠展开的接线（净 +4）。
# 2026-10-14 再上调到 2508：节日页的行从构造起就挂在页面自己的持有容器里（无父的
# SettingRow 一旦 setVisible 就是顶层窗口，会闪小窗），于是它们的行**也要**在域装配
# 前登记进 claimed，否则会掉进「待分类（开发期）」（+3）。
# 2026-10-16 上调到 2515（设置页外观打磨分批，本文件净 +14）：窗口图标两处接线（import
# +1、setWindowIcon 与注释 +3）、侧栏容器换成按字体算宽的 SettingsSidebarPane（-1，主体
# 在 pet/settings_widgets.py）与两处行距下调（配对注释 +5）、常规域的高级组装配（+1 与其
# 分层口径注释 +5）。控件本体、宽度计算与组描述分别落在 settings_widgets /
# settings_page_guide，本文件只留装配与接线。**同批第二轮把预算内余量用掉、回到 2515**：
# 「光标隐藏时自动穿透」从高级组移回「窗口与系统」、高级组只剩「直播捕获兼容」、默认最大
# 阅读宽度换成 CONTENT_READING_MAX_WIDTH（import +1）、开机自启的范围声明改由
# settings_pet_controls 的作用域 pass 拆成行内标注（-2），其余靠收掉几处重复注释对齐。
# 2026-10-16 上调到 2526（允许桌宠跨屏开关，本文件净 +11）：常规域「窗口与系统」
# 多一行（行装配 8 行 + claim 表加一个 id + 保存回写 2 行）。控件本体与两条说明
# 文案落在 settings_pet_controls（`CROSS_SCREEN_HINT` 与作用域登记），本文件只留
# 装配与接线；行内文案表仍是唯一来源。按文件约定预算只随实测校准，不为达标压缩
# 行宽/合并语句；拆分仍是待办。
# 2026-10-17 累计校准到 2535：main 上 PR267 落地后实测 2533（2526 + TTS provider 化的净 +7），
# 本支的每日一签接线再 +2，合并树实测正是 2535。抽签的页装配不在本文件——它作为「互动」
# 域第四个页内标签由 settings_interaction 挂载（与天气同口径），避免这个"上帝对话框"再涨。
# 仍按文件约定只随实测校准。
# 2026-10-18 上调到 2539（待办语音播报，本文件净 +4）：待办提醒分区多一行
# `SettingRow("todo_reminder_speak", ...)`（行装配 3 行 + 保存回写 1 行；claim 表那行
# 只是多一个 id，不增行）。控件本体在 settings_pet_controls，文案只有行内这一份来源。
# 仍按文件约定只随实测校准，不为达标压缩行宽/合并语句；拆分仍是待办。
# 2026-10-18 上调到 2561（自言自语内容项显隐解耦，本文件净 +22）：周期气泡的细项
# 显隐拆成「节奏项只跟周期开关」+「内容项（显示时间/候选内容/图片目录/配图概率）
# 跟周期或点击任一开启」——新增 `_update_self_talk_content_controls`（含 docstring）
# 与 `_update_self_talk_controls` / `_update_click_self_talk_controls` 两处调用的接线，
# 行数即这两个函数的净增。显隐规则必须贴着这两处开关的 toggled 接线（拆成外部函数
# 反而把"哪一档跟哪个开关"这条唯一契约切散），故按文件约定校准到实测值。
# 2026-10-18 上调到 2563（互动域新增「快捷键」页内标签，本文件净 +2：一行 import
# + 保存路径一行 `save_hotkey_settings`）。行的装配在 settings_hotkeys（新模块），
# 本文件只留接线——这是既定口径（settings_quiet/weather/divination 同形）。
# 2026-10-18 上调到 2580（Ctrl+F 聚焦搜索框 + 搜索索引纳入「更新」页作者行，本文件
# 净 +17：两条 import、`_focus_search_box` 槽与其接线、索引来源多一类候选）。
# 2026-10-19 上调到 2594（搜索框 ↑/↓ 逐条翻命中，本文件净 +14：`_search_settings`
# 改成 `advance: int` 步长并补 docstring、`eventFilter` 四键映射）。这一改只动键盘
# 交互，没有新页面/新控件组可拆，按「拆不动则校准到实测」处理。
# 2026-10-19 上调到 2600（同一处再 +6：`eventFilter` 加修饰键闸门——只拦裸键/小键盘键，
# 带 Ctrl/Alt/Shift 的 ↑↓ 透传，避免抢走输入法候选导航）。仍是键盘边界，同上处理。
# 2026-10-20 上调到 2606：新增「角色与素材」页。**页面本体拆到
# pet/character_packs_page.py**（按本文件预算注释的规矩：新页面不许在上帝类里堆代码），
# 这里只加 6 行接线（import + _add_page + 3 行注释）。实测 2606。
# 2026-10-21 上调到 2620：新增「功能」域（功能模块启用/停用卡片）。**页面本体拆到
# pet/settings_features.py**，本文件净 +14：`_features_page` 初始化与构造接线、
# `domain_content` 一行、`_write_config` 末尾统一 save 前的 staged 写回委托。
# 实测 2620。
# 2026-10-21 上调到 2664：期 3 模块门控（voice 语音闸 + music 音乐闸）叠加后实测
# 2664。**前一笔已达 2653（期 3a voice 提交未同步校准，预算从 2637 起就红了）**，
# 本次一并校准；差值来自「按激活挂出/跳键」的分支行（每组 3~5 行，无新增页面）。
# 按文件约定只随实测校准，不为达标压行（拆分仍是待办）。
# 2026-10-21 上调到 2687：AI 域「工具（Agent）」组 claim 增加写工具 2 键
# （chat_agent_write_enabled / chat_agent_write_root），单行拆成 10 行，净 +9。
# 只随实测校准，不为达标压行（拆分仍是待办）。
# 2026-10-22 上调到 2688：v1-beta 审计时间线入口 claim 增加 1 键
# （chat_agent_timeline，行本体与对话框都在 chat/ai_settings_page.py 与
# chat/agent_timeline_dialog.py），本文件净 +1。只随实测校准。
# 2026-10-22 上调到 2722：AI 域新增「场景扮演」组的一行 claim（roleplay_enabled /
# roleplay_scene），行本体在 _AiSettingsPage。实测 2722。
# 2026-10-23 合并校准到 2736（feat/agent-v1-screen × main 4.5.0 总装）：本文件
# 净增 = v1-beta 的「记忆」同构入口与「工具（Agent）」组 12 行 + 4.5.0 的
# 「对话历史」claim 与口径注释 2 行，两条分支各自合入时都绿，叠加后越线
# （2722 → 2734 / 2724，合并实测 2736）。红线是组合性质，按合并后实测校准。
# 2026-10-24 受控执行 v2 合入叠加两行 claim（chat_agent_exec / chat_agent_exec_status），
# 行本体与「可用配方与状态」对话框都在 chat/ai_settings_page.py 与 chat/exec_status_dialog.py。
# 红线是组合性质，按合并后实测校准。
MODERN_SETTINGS_DIALOG_PY_LINE_BUDGET = 2671  # 2026-11-27 C 线第三刀：桌宠/菜单两域原地搬出，实测 2621 + 50 行余量
# 2026-11-27（C 线第三刀，把上一档「余量 0」这个信号兑现）：
# `_rebuild_domain_navigation` 里两块**原地**换成一行委派——
# ① 「桌宠」域（显示与音乐 / 动作与碰撞 / 角色与素材三张页内标签，含 music_* / collision_* /
#    foobar_* 的 claim 与 settings_music 的行构建器）→ pet/settings_domains/deskpet.py；
# ② 「菜单」域（菜单编排 / 快捷启动 / 外观，含 context_menu_layout / quick_launch_apps /
#    menu_* / egg_* 的 claim）→ pet/settings_domains/menu.py。
# 为什么能原地搬：两块只依赖骨架传进来的 claim / claim_prefix / page_content 闭包与宿主公开
# 属性，不读 old_pages、不碰侧栏/页面栈/搜索索引/写盘；认领顺序逐字未动，所以「待分类
# （开发期）」成员、页面栈顺序、写盘 CAS（_write_config 的 reload → set → save）全不变。
# 实测 2694 → **2621**，预算按实测 + 50 行余量下调到 **2671**（余量 50）。
# 守卫：tests/test_settings_domain_split.py（委派计数 / 域形状 / 保存链回卷 / 不碰骨架状态）。
# ——上一档（2026-11-14，当时实测 2694、余量 0）的来历保留在下面，其「余量 0 是刻意的」口径已由本条取代——
# 2026-11-14（D4.5-B2/A10）：收到「用户必须能开/能看」的要求后，设置页只加这 4 行——
# 行本体 `build_channel_row()`、弹窗与文案全在 pet/agent_link/channel_dialog.py（新模块）。
# 按本文件口径（新职责先进模块、确需上调必须带日期与理由）校准到当时实测值 2694。
# 2026-10-25（issue #377「回收内存」两行）后实测 2687：本文件只加 import 1 行、常规域
# 装配 2 行与保存回写 2 行（控件、行与文案都在 pet/settings_memory.py）。仍在 2690
# 以内，预算不动；余量只剩 3 行，下一次动本文件前先想清楚归属模块。
# 2026-10-31 issue #367：保存链只加 1 行 `settings_pet_controls.write_bubble_click_through(self)`，
# 实测 **2690 / 预算 2690（余量 0）**；注入逻辑在 pet/bubble_click_through.py，未抬预算。
# 2026-10-31 4.5.0 收口复测：实测 **2678 / 预算 2690（余量 12）**。上一笔的 2690 是当时
# 中间态的数；此后本文件继续变薄——灵动岛图标下拉的项清单与「配置值不在项里就保持原值」
# 的回填语义在 pet/settings_domains/island_icon.py，「回收内存」两行由 pet/settings_memory.py
# 自建自存，气泡穿透写回在 settings_pet_controls 里只剩 1 行。预算常量不动（余量 12 已回到
# 文件约定的 10 行以上口径），本笔只订正实测值。
# 4.5.0 C 线（2026-10-24）把三个主干文件按职责拆开后的实测值 + 10 行余量：
# 零余量会把任何一行热修都逼成“先改预算常量”，反而让绊线变成噪声。
# 新职责仍先进对应模块（services/、screen_host/、chat/ 下的职责模块），不在骨架里堆；
# 靠压行/合并语句/删注释达标是反向优化。确需继续上调必须带日期与理由并同步 AGENTS。
APP_PY_LINE_BUDGET = 2754  # F2: measured 2694 + 60
# 2026-10-30 CPU 专项（省电模式在 overlay 拓扑落地）：本文件 +8 行 = 1 行 import +
# 4 行 _build 里的 governor 创建与钩子替换 + 2 行真输入回调组合 + 1 行退出收口；
# 降帧逻辑全部在 pet/overlay_idle_fps.py（205 行，独立模块）。实测 6792，预算按实测
# 校准到 6792（余量 0，下次动本文件请先想清楚归属模块——这条链上再加一行就该拆了）。
# 2026-10-31 P4（联动接缝优先级）：**预算下调 6792 → 6782**，这是本文件第一次变薄。
# 顺序是「先减后加」：① 把 `class _LinkAnimChain`（39 行，驱动器 extras）搬进
# pet/overlay_link_chain.py（−39，职责归属从骨架改成 presentation 的联动动作链，
# 一行逻辑未改）② 顶部补 1 行 import（+1）③ `request_link_anim` 加关键字
# `priority` 与待播优先级判据（+9）④ 播完/idle 清优先级（+3）⇒ 净 −26，
# `wc -l pet/overlay_shell.py` 实测 **6766**。预算 = 6766 + 16 行呼吸 = 6782
# （零余量曾逼得任何一行热修都得先改常量；那 16 行是给下一次真正需要热修的改动）。
# 2026-10-31 issue #367：气泡穿透注入从壳里移到 `pet/bubble_click_through.py`，壳只留
# 4 个调用点 + 1 行 import，实测 **6777 / 预算 6782（余量 5）**；预算未抬。
OVERLAY_SHELL_PY_LINE_BUDGET = 6782  # 实测 6777（2026-10-31 #367 注入拆出后）
# 2026-10-31 二次校准：AI 对话附件异步批让 `pet/chat/widgets.py` 从 2650 长到 **2755**
# （附件发送快照/等待/派发 + 记忆隐私注入；取材本体已拆到 `chat/attachment_prepare.py`）。
# **预算数值仍不动**（2787），真实余量只剩 32 行：下一次动它前先拆职责，不要靠抬预算。
# 2026-11-14 D4.5-C2：现代窗「清空当前会话」补二次确认。职责按规则**先拆**——那张框与
# 文案进新模块 `pet/chat/clear_confirm.py`（两台窗共用唯一一份），骨架只留 3 行钩子
# （函数级 import + 守卫 + return）与 4 行理由；`wc -l` 实测 **2793**（+4），预算按同一条
# 规则「实测 + 10 行呼吸」校准为 **2803**。为什么不塞进 `DeleteConversationDialog`：那个类
# 只是框的形状，而「清空说什么话」是清空自己的语义，两套窗各写一遍正是这次漏掉的成因。
CHAT_WIDGETS_PY_LINE_BUDGET = 2803  # 实测 2793（2026-11-14 C2 清空确认钩子 +4），余量 10

# 2026-10-31 4.5 收口：助手面板加入第五个骨架守卫。此前它刻意无守卫（还有接线批次在
# 继续增长它）；现在 P0 三修、检索/任务中心、写授权确认面都已落地，接线批停手，按规则
# 钉成 `wc -l` 实测 **8106** + 10 行呼吸 = **8116**。它已经很大：新职责优先进
# `pet/assistant/` 的责任模块（search_ui / jobs_ui / write_confirm / plan_* 是先例），
# 不要靠压行或删注释达标；下一次真要长面板，先拆再按同一条规则校准。
# 2026-11-10 R2-Wiring 校准：Harness 引擎接线（提交/停止/插话/审批/收口）按规则
# **先拆职责**——整条约 300 行进了新模块 `pet/assistant/harness_lane.py`，面板只剩四行
# 钩子（发送/停止/插话/释放）。钩子之后 `wc -l` 实测 **8124**，故按同一条规则
# （实测 + 10 行呼吸）校准为 8133；预算数值只随实测走，不为过线压行或删注释。
# 2026-11-10 R2 收尾（第三轮）：Harness 会话侧栏、关窗 detach、迁移入口按同一条规则
# **先拆职责** —— 会话索引/读回进新模块 `pet/assistant/harness_sessions.py`，迁移入口进
# `pet/assistant/harness_import.py`，面板只留钩子（列表合并 2 行、点击分叉 2 行、
# 关窗策略 3 行、存活判据 2 行）。钩子之后 `wc -l` 实测 **8144**，预算按「实测 + 10 行
# 呼吸」校准为 8154。
# 2026-11-11 D3.3（助手 UI 高价值改进，7 项）：同样**先拆职责** —— 状态行那枚「重试」
# 的控件、措辞接线、行内对齐全部进新模块 `pet/assistant/state_row.py`，面板只留一行钩子
# （import 1 行 + `attach_state_action` 1 行 + `_set_state` 里的 `sync` 1 行）与文件卡的
# 宿主标志 2 行；`header_title()` 的规则改写（只写用户起的会话名）与它的理由 3 行；
# 迁移入口接线 +2 行（设置页信号）、撤掉侧栏那条 −1 行。改动之后 `wc -l` 实测 **8186**
# （8173 → 8186，+13），预算按同一条规则「实测 + 10 行呼吸」校准为 **8196**。
# 为什么这 13 行值得留：它们全是钩子与理由，没有一行是新逻辑——重试的显隐/措辞/接线
# 在 `state_row.py`，文件卡的形状在 `attachment_tray.py` 与 QSS，迁移正文仍在 `migrate_ui.py`。
# 2026-11-12 R3（附件进工作区 + 账本/清场 + 重试按账本解析 + 验证档三态）：整条职责进
# 新模块 `pet/assistant/harness_attachments.py`（复制/校验/去重/预算/收回）与本协作对象
# 的 `pet/assistant/harness_lane.py`，面板只多一个关键字（把**按下发送那一刻**的附件
# 快照交给接线层：复制、记账、清场认同一份）。`wc -l` 实测 **8188**（+2），预算不动。
# 2026-11-29：后台交付通知接线迁入 notify.py，实测 8136 → 8052。
ASSISTANT_PANEL_PY_LINE_BUDGET = 8102  # 按拆分后实测 + 50 行余量下调。
AGENT_LINK_INIT_PY_LINE_BUDGET = 5799  # 2026-11-29：摄入去重拆出后 5749 行，余量 50。
# 为什么必须长：迁移页要一个**看得见**的入口（侧栏第三条）+ 一个整页接管主区的页，
# 正文/按钮/进度/结果/拒绝项全部拆进 `pet/assistant/migrate_ui.py`，骨架只剩四处钩子
# （页常量、建页、懒建分支、`open_migration`）与侧栏信号接线，共 +29 行（8144 → 8173）。
# 预算按既有规则 = 实测 + 10 行呼吸；`AGENTS.md` 的骨架预算表同一数字已同步。

def _read(name: str) -> str:
    return (PET_DIR / name).read_text(encoding="utf-8")


def test_pure_logic_modules_do_not_import_qt():
    # 节日提醒的纯逻辑/纯数据模块同样必须零 Qt（2026-09-16 加入，随功能一起
    # 把"纯逻辑层零 Qt"从约定升级为机器化守卫；festival_service/festival_settings
    # 不在本列——前者属服务层、后者属 UI 层，本就不受此约束）。
    # 2026-09-23 加入 overlay_settings_command：D12 指令通道的写/读/消费与拓扑门
    # 必须零 Qt——独立设置进程（pet/__main__.py --settings）禁止导入 pet.app/
    # overlay_shell，env 读取的唯一实现只能落在两侧都能 import 的轻模块里。
    # 2026-10-07 加入 net_monitor：网络信息（issue #172）的采样核心（计数器/
    # 延迟探测/文案）必须零 Qt——它跑在后台采样线程里，GUI 侧只读快照；
    # network_info.py 是弹窗的数据层（属地解析/连通性/文案），同样零 Qt。
    for name in (
        "collision.py", "physics.py",
        "festival/calendar.py", "festival/data.py", "festival/__init__.py",
        "festival/quotes_cn.py", "festival/quotes_west.py",
        "festival/quotes_west_movie.py", "festival/quotes_west_game.py",
        "festival/quotes_west_song.py", "overlay_settings_command.py",
        # 「回收内存」(#210)：过滤真值表与 ctypes 薄封装必须零 Qt——后台线程里
        # 跑的就是这一层，单测也在无 Qt 的替身上验（ctypes 全 mock）。
        "memory_trim.py",
        "net_monitor.py", "network_info.py",
        # 2026-10-07 加入 music_title：标题清洗/解析是取词链路的前处理，规则要能
        # 脱离 Qt 单独跑真值表（误伤防护的用例都是纯字符串）。
        "music/title.py",
        # 2026-10-07 加入 island_segments/sys_monitor（灵动岛段契约 P1）：段注册
        # 契约与 CPU/内存采样核心必须零 Qt——采样跑在后台线程，测宽靠调用方
        # 注入的 QFontMetrics（依赖注入，本模块不 import PySide6）。
        # 2026-10-07 加入 island_layout（P1 Slice D2 下沉）：段数据/落位/收缩流水线
        # 是纯几何，度量对象同样注入——收缩逐级触发/逆序恢复这些规则要能在没有
        # 窗口、没有真实字体、没有屏幕的替身上直接验，就必须零 Qt。
        "island/segments.py", "sys_monitor.py", "island/layout.py",
        # 4.5.0 B-2：模块声明装载器由 pet/features.py 在启动早期 import（任何可选
        # 服务构造之前），所以它连间接拉进 Qt 都不允许——声明解析/入口存在性
        # 检查都必须是纯 stdlib + 文件系统。
        "module_manifest.py",
        # 4.5.0 P2-1（扮演状态 v1+v2）：状态清洗/推进/渲染与凭据形态表必须零 Qt——
        # 前者由 ChatSession.from_dict 在**会话解析路径**上调用（不含窗口），
        # 后者被三条闸共用（记忆落库 / 播报 / 扮演状态）。真值表要能脱离 Qt 单测。
        "chat/roleplay_state.py", "chat/credential_shapes.py",
        # 2026-10-25 授权档位（`confirm` / `always`）与免确认记录：跑在协调器线程里、
        # 不建窗口，档位判定与记录写入都要能在没有 Qt 的进程里完整验证。
        "chat/exec_trust.py",
        # 2026-11-12 R3：附件进工作区的复制/校验/路径防逃逸是纯文件操作，判据（字节
        # SHA 一致、同名去重、预算）要能脱离 Qt 单测——它跑在发送口上，不许为了
        # 测它去建窗口。
        "assistant/harness_attachments.py",
        # 4.5 A1（PR #383）：X11 输入区域的判据（窗口形状 → 矩形序列，含唯一一份
        # alpha 阈值）与 ctypes 薄封装（XFixes 调用）必须零 Qt——判据要能在没有
        # X 会话、没有窗口的进程里穷举真值表；封装只在真 X11 会话里被调用。
        "input_region.py", "platform_x11_input.py",
        # 4.5 F6（P2-10 / P2-11）：三套播放器的共同契约与节拍决策必须零 Qt——
        # 协议只用 typing/dataclass 表达（否则"纯逻辑层"被拉进 Qt），节拍决策要
        # 能在没有定时器/窗口的进程里穷举真值表（plan_* 是纯函数）。
        "clip_protocol.py", "clip_interval.py",
    ):
        src = _read(name)
        assert "PySide6" not in src, f"{name} 引入了 Qt 依赖，破坏纯函数层定位"


# Personal Agent v3（pet/scheduler/，2026-10-23）：纯逻辑层零 Qt，且整条调度代码路径
# 不 import 任何 provider/模型模块（SPEC §2.12 末行 + §4.3-6）。
SCHEDULER_PURE_MODULES = (
    "model.py",
    "timeline.py",
    "policy.py",
    "engine.py",
    "audit.py",
    "store.py",
    "todo_adapter.py",
)
SCHEDULER_PROVIDER_MARKERS = ("providers", "edge_tts", "openai", "anthropic", "aiohttp", "requests")


def _offender_text(offenders) -> str:
    return chr(10).join(offenders)


def test_scheduler_pure_layers_are_qt_free():
    """调度器的判定层不许碰 Qt：所有时间/在场/结局判定都要能无窗口复算。"""
    package = PET_DIR / "scheduler"
    assert package.is_dir(), "pet/scheduler/ 缺失（v3 定时任务调度器的产物）"
    names = {path.name for path in sorted(package.glob("*.py"))}
    assert names >= {"__init__.py", *SCHEDULER_PURE_MODULES}
    offenders = []
    for name in SCHEDULER_PURE_MODULES:
        path = package / name
        assert path.is_file(), f"pet/scheduler/{name} 缺失"
        for lineno, stripped in _import_lines(path):
            for banned in ("PySide6", "PyQt"):
                if re.search(rf"{re.escape(banned)}", stripped):
                    offenders.append(f"scheduler/{name}:{lineno}: {stripped}")
    assert not offenders, "scheduler 纯逻辑层引入了 Qt 依赖：" + _offender_text(offenders)


def test_scheduler_never_imports_model_providers():
    """INV-5 / §2.12：调度器不调用任何模型、不联网——代码路径里不许出现 provider 模块。"""
    offenders = []
    for path in sorted((PET_DIR / "scheduler").glob("*.py")):
        for lineno, stripped in _import_lines(path):
            for marker in SCHEDULER_PROVIDER_MARKERS:
                if re.search(rf"{re.escape(marker)}", stripped):
                    offenders.append(f"scheduler/{path.name}:{lineno}: {stripped}")
    assert not offenders, "调度器引入了模型/网络依赖：" + _offender_text(offenders)


def test_decode_fanout_does_not_depend_on_window_or_player():
    src = _read("decode_fanout.py")
    for banned in ("pet.window", "pet.webm_clip", "from .window", "from .webm_clip",
                   "import window", "import webm_clip"):
        assert banned not in src, f"decode_fanout 反向依赖 {banned}，破坏单向依赖"


# 受控执行 v2（pet/agent_exec/，2026-10-23 阶段一、2026-10-23 阶段二、2026-10-24 阶段三a）：
# 包内分两层。
# 纯逻辑层（schema/recipes/policy/request + 阶段三的 audit/confirm/testhooks）零 Qt /
# 零子进程 / 零网络——它们跑在闸门与协调器线程里，对抗用例（路径逃逸、注入形态、
# 审计 schema）也要能在没有窗口、没有网的替身上直接跑。`audit.py` 只做 JSONL + fsync，
# `confirm.py` 只是确认框抽象 + 测试 fake，都不需要 GUI 就能被完整验证。
# 执行层（job/env/executor + 阶段三的 observe/coordinator）必须用 ctypes 调 Win32，
# 并复用 `subprocess.list2cmdline` 做命令行序列化（§1.1，纯函数、不派生进程），因此
# 这一层只禁 Qt / 网络，同时对「subprocess 只用于 list2cmdline」「env.py 不读进程环境」
# 「不引用 ffmpeg 的 win_job」三条各自加机器守卫。
EXEC_PURE_LOGIC_MODULES = (
    "schema.py",
    "recipes.py",
    "policy.py",
    "request.py",
    "audit.py",
    "confirm.py",
    "testhooks.py",
)
EXEC_EXECUTOR_MODULES = (
    "job.py",
    "env.py",
    "executor.py",
    "observe.py",
    "coordinator.py",
    "identity.py",
    "exe.py",
    "port.py",
)

EXEC_PURE_LOGIC_BANNED = ("PySide6", "PyQt", "subprocess", "socket", "urllib", "http.client", "requests")
EXEC_EXECUTOR_BANNED = ("PySide6", "PyQt", "socket", "urllib", "http.client", "requests")


def _import_lines(path):
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith("from ") or stripped.startswith("import "):
            yield lineno, stripped


def test_agent_exec_policy_layer_is_pure_logic():
    package = PET_DIR / "agent_exec"
    assert package.is_dir(), "pet/agent_exec/ 缺失（受控执行 v2 阶段一的产物）"
    names = {path.name for path in sorted(package.glob("*.py"))}
    assert names >= {"__init__.py", *EXEC_PURE_LOGIC_MODULES}
    offenders = []
    for name in EXEC_PURE_LOGIC_MODULES:
        path = package / name
        assert path.is_file(), f"agent_exec/{name} 缺失"
        for lineno, stripped in _import_lines(path):
            for banned in EXEC_PURE_LOGIC_BANNED:
                if re.search(rf"\b{re.escape(banned)}\b", stripped):
                    offenders.append(f"agent_exec/{name}:{lineno}: {stripped}")
    assert not offenders, "agent_exec 纯逻辑层引入了 Qt/子进程/网络依赖：\n" + "\n".join(offenders)


def test_agent_exec_executor_layer_imports_only_what_it_needs():
    package = PET_DIR / "agent_exec"
    assert {path.name for path in sorted(package.glob("*.py"))} >= set(EXEC_EXECUTOR_MODULES)
    offenders = []
    for name in EXEC_EXECUTOR_MODULES:
        path = package / name
        source = path.read_text(encoding="utf-8")
        for lineno, stripped in _import_lines(path):
            for banned in EXEC_EXECUTOR_BANNED:
                if re.search(rf"\b{re.escape(banned)}\b", stripped):
                    offenders.append(f"agent_exec/{name}:{lineno}: {stripped}")
        tree = ast.parse(source)
        # 注释与 docstring 里提到 `subprocess.Popen` 不算违规，只扫真代码（AST）。
        attributes = {
            node.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute)
            and node.attr in {"Popen", "list2cmdline", "run", "call", "check_output"}
            and isinstance(node.value, ast.Name)
            and node.value.id == "subprocess"
        }
        # subprocess 只许用纯函数 list2cmdline（§1.1：执行路径不用 Popen 建进程）
        assert attributes <= {"list2cmdline"}, (
            f"agent_exec/{name} 用了 subprocess.{sorted(attributes - {'list2cmdline'})}"
        )
        # 不与 ffmpeg 的模块级共享 Job 复用终止域（§2.4.2）
        imports = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imports.append(node.module or "")
        assert not any("win_job" in module for module in imports), (
            f"agent_exec/{name} 引用了 pet/win_job.py（语义不同，禁止复用）"
        )
    assert not offenders, "agent_exec 执行层引入了 Qt/网络依赖：\n" + "\n".join(offenders)

    # 环境必须从空构造（§2.6.1）：env.py 连 os.environ / os.getenv 都不许出现在代码里，
    # 否则「绝不 os.environ.copy()」就退化成一句注释。（按 AST 扫代码，注释与
    # docstring 里提到这个名字不算违规。）
    env_tree = ast.parse((package / "env.py").read_text(encoding="utf-8"))
    reads_process_env = [
        node.attr
        for node in ast.walk(env_tree)
        if isinstance(node, ast.Attribute)
        and node.attr in {"environ", "getenv"}
        and isinstance(node.value, ast.Name)
        and node.value.id == "os"
    ]
    assert not reads_process_env, "env.py 读了进程环境：环境必须从空环境构造"


# TTS provider 层（pet/tts/）的机器化守卫（2026-10-17 加入）：provider 是可被第三方
# 照抄的模板（docs/ADDING-A-TTS-PROVIDER.md），两条红线写在 pet/tts/base.py 的模块
# 文档里——① 顶层不得 import Qt；② 可选/重量级依赖（edge_tts、aiohttp…）只能延迟到
# synth() 里 import。违反的代价是「每个用户白付这笔 import」或「无 Qt 环境测不了」，
# 所以这里把它守住：只扫模块顶层（不含函数体内的延迟 import）。
_PET_TTS_TOP_LEVEL_BANNED = (
    "PySide6", "PyQt",            # provider 是纯逻辑 + 一层 IO，不许碰 Qt
    "edge_tts", "aiohttp", "requests",  # 可选/重量级依赖：必须延迟到 synth() 内
)


def test_tts_providers_keep_top_level_imports_light():
    providers = sorted((PET_DIR / "tts").glob("*.py"))
    assert providers, "pet/tts/ 下应当有 provider 模块（别把守卫扫空了还不自知）"
    offenders: list[str] = []
    for path in providers:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.startswith(("import ", "from ")):
                continue  # 只扫顶层：函数体内的延迟 import 缩进了，不在此列
            if any(banned in line for banned in _PET_TTS_TOP_LEVEL_BANNED):
                offenders.append(f"pet/tts/{path.name}:{number}: {line.strip()}")
    assert not offenders, (
        "pet/tts/*.py 顶层引入了 Qt 或重量级/可选依赖（见 pet/tts/base.py 的写 provider 红线）：\n"
        + "\n".join(offenders)
    )


# 多进程多宠退役层（PHASE4_DESIGN.md §3 T6 清单，4.4a 停用 / 4.4b 删除）。
# 4.4a 机器化守卫：**overlay 新路径**（单合成窗渲染面）必须零 import 这些
# 模块——新架构的多宠碰撞/身份/生命周期全部在进程内 sprite 世界自足，
# 一旦回潮就是"新路径又骑回多进程 IPC/文件锁"的架构倒退。
# 4.4b 追加守卫：这些模块文件本身必须**不存在**（删除刀不许被静默回退），
# 且全 pet/ 树（不只新路径）不得再 import 它们。
RETIRED_MULTIPROCESS_MODULES = (
    "collision_ipc",
    "collision_codec",
    "collision_client",
    "collision_debug",
    "instance_launcher",
    "child_pet_cleanup",
)


def test_retired_multiprocess_layer_files_are_gone():
    """4.4b 机器化守卫：退役层文件必须不存在（防"删了又被合回来"）。"""
    present = [name for name in RETIRED_MULTIPROCESS_MODULES
               if (PET_DIR / f"{name}.py").exists()]
    assert not present, (
        "多进程多宠退役层文件回潮（T6 清单已删除）：\n" + "\n".join(present)
    )


def test_pet_tree_has_zero_retired_layer_imports():
    """4.4b 机器化守卫：整个 pet/ 树（含 legacy 路径）零 import 退役层模块。

    与上一条互补：文件不存在是"删干净"，本条约住"任何模块都不得再 import"
    （含函数级延迟 import 与 from pet.xxx 绝对写法）。
    """
    offenders = []
    for path in sorted(PET_DIR.rglob("*.py")):
        for lineno, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if not (stripped.startswith("from ") or stripped.startswith("import ")):
                continue
            for retired in RETIRED_MULTIPROCESS_MODULES:
                if re.search(rf"\b{retired}\b", stripped):
                    offenders.append(f"{path.name}:{lineno}: {stripped}")
    assert not offenders, (
        "pet/ 内仍有 import 多进程多宠退役层（架构倒退）：\n"
        + "\n".join(offenders)
    )


# 死面 facade 退役（2026-10-09，bug 狩猎 F4 清理）：config_domains 是「只建不用」
# 的配置域 facade——五个 ``Config.*_config`` 方法全仓零产品调用方（只有它自己的
# 测试在用），留着只会让人按假象面改代码踩空。整层删除后按退役层先例守卫：
# 文件必须不存在，且全 pet/ 树不得再 import——防「死面被静默合回」。
RETIRED_DEAD_FACADE_MODULES = ("config_domains",)


def test_retired_dead_facade_files_are_gone():
    """死面 facade 机器化守卫：文件必须不存在（防"删了又被合回来"）。"""
    present = [name for name in RETIRED_DEAD_FACADE_MODULES
               if (PET_DIR / f"{name}.py").exists()]
    assert not present, (
        "死面 facade 文件回潮（2026-10-09 已整层删除）：\n" + "\n".join(present)
    )


def test_pet_tree_has_zero_dead_facade_imports():
    """死面 facade 机器化守卫：整个 pet/ 树零 import（含函数级延迟 import）。"""
    offenders = []
    for path in sorted(PET_DIR.rglob("*.py")):
        for lineno, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if not (stripped.startswith("from ") or stripped.startswith("import ")):
                continue
            for retired in RETIRED_DEAD_FACADE_MODULES:
                if re.search(rf"\b{retired}\b", stripped):
                    offenders.append(f"{path.name}:{lineno}: {stripped}")
    assert not offenders, (
        "pet/ 内仍有 import 死面 facade（2026-10-09 已整层删除）：\n"
        + "\n".join(offenders)
    )


# 旧版右键菜单退役层（2026-10-08 全量退役，见
# docs/PR-REPORT-LEGACY-MENU-RETIREMENT-2026-10-08.md）。
# 守卫分三层，同多进程层先例：
#   ① 退役文件必须**不存在**（删除刀不许被静默回退）；
#   ② 整个 pet/ 树不得再 import 退役模块；
#   ③ 退役符号（旧版建造器 / 旧模板装载 / 模板切换）不得在任何一行重新出现——
#      包括函数体、字符串与注释：这些符号一旦回潮，就意味着"又有一棵菜单树按
#      模板分流"，正是本次删掉的东西。
# 退役配置键另有一条更精确的守卫（test_retired_menu_template_key_confined_to_migration）：
# 它必须还能被**迁移**引用一次（丢旧值），但不许再被任何消费方读/写。
RETIRED_LEGACY_MENU_PATHS = (
    "context_menus/legacy.py",
    "context_menus/menu_styles/legacy.py",
    "menu_templates/legacy.json",
    "menu_templates/modern.json",
)
RETIRED_LEGACY_MENU_MODULES = (
    "context_menus.legacy",
    "menu_styles.legacy",
)
RETIRED_LEGACY_MENU_SYMBOLS = (
    "build_legacy_menu",
    "apply_legacy_menu_style",
    "load_menu_template",
    "normalize_template_id",
    "add_template_switch",
)
#: 已退役的右键菜单模板键：只允许出现在 config.py 的迁移函数里。
RETIRED_MENU_TEMPLATE_KEY = "context_menu_template"
RETIRED_MENU_TEMPLATE_MIGRATION = "pet/config.py::_migrate_menu_template_config"


def test_retired_legacy_menu_files_are_gone():
    """退役的旧版菜单文件必须不存在（防"删了又被合回来"）。"""
    present = [rel for rel in RETIRED_LEGACY_MENU_PATHS
               if (PET_DIR / rel).exists()]
    assert not present, (
        "旧版右键菜单退役层文件回潮（已全量删除）：\n" + "\n".join(present)
    )


def _function_block(source: str, name: str) -> tuple[int, int, str]:
    """按缩进切出一个方法体（返回 (起始行号, 结束行号, 文本)）。"""
    lines = source.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(f"    def {name}"))
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if lines[i].startswith("    def ") or lines[i].startswith("    @"):
            end = i
            break
    return start, end, "\n".join(lines[start:end])


def test_retired_menu_template_key_confined_to_migration():
    """退役的模板键在 pet/ 里只许存活于迁移函数内（丢旧值的那一处）。

    这是"读入即弃"的机器判据：别处再出现这个键，就等于又有一个消费方读它
    （配置重新分叉）；迁移函数里出现则是必须的——旧存档得有个地方丢掉它。
    """
    config_src = (PET_DIR / "config.py").read_text(encoding="utf-8")
    _, _, block = _function_block(config_src, "_migrate_menu_template_config")
    assert RETIRED_MENU_TEMPLATE_KEY in block, (
        f"{RETIRED_MENU_TEMPLATE_MIGRATION} 必须仍丢弃这个键（旧存档的去向）")
    outside = [(no, line) for no, line in enumerate(config_src.splitlines(), 1)
               if RETIRED_MENU_TEMPLATE_KEY in line]
    block_start, block_end, _ = _function_block(config_src, "_migrate_menu_template_config")
    offenders = [
        f"pet/config.py:{no}: 退役键出现在迁移函数之外"
        for no, _line in outside
        if not (block_start + 1 <= no <= block_end)
    ]
    for path in sorted(PET_DIR.rglob("*.py")):
        if path.name == "config.py":
            continue
        for lineno, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(rf"\b{RETIRED_MENU_TEMPLATE_KEY}\b", line):
                offenders.append(f"{path.name}:{lineno}: {line.strip()}")
    assert not offenders, (
        "退役的右键菜单模板键回潮（只许在迁移函数里丢旧值）：\n"
        + "\n".join(offenders)
    )


def test_pet_tree_has_zero_retired_legacy_menu_references():
    """整个 pet/ 树零退役菜单符号：谁再把旧版建造器/模板装载/模板键写回来，
    这里就红——比"文件不存在"更严，挡住"换个文件名复活"与"注释里留老路"。"""
    offenders = []
    for path in sorted(PET_DIR.rglob("*.py")):
        for lineno, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), 1):
            for retired in RETIRED_LEGACY_MENU_SYMBOLS:
                if re.search(rf"\b{retired}\b", line):
                    offenders.append(f"{path.name}:{lineno}: {line.strip()}")
            stripped = line.strip()
            if not (stripped.startswith("from ") or stripped.startswith("import ")):
                continue
            for retired in RETIRED_LEGACY_MENU_MODULES:
                if re.search(rf"\b{re.escape(retired)}\b", stripped):
                    offenders.append(f"{path.name}:{lineno}: {stripped}")
    assert not offenders, (
        "pet/ 内仍有旧版右键菜单退役层引用（架构倒退）：\n"
        + "\n".join(offenders)
    )


def _overlay_new_path_modules() -> tuple[str, ...]:
    """新路径模块清单：overlay_* / sprite_* / pet_sprite / tick_* / island_bridge。

    按目录枚举（而不是硬编码文件名）——新路径新增模块自动纳入守卫，
    不会因为"忘了加名单"漏掉一次回潮。
    """
    patterns = ("overlay_*.py", "sprite_*.py", "tick_*.py")
    names = {"pet_sprite.py", "island/bridge.py"}
    for pattern in patterns:
        names.update(p.name for p in PET_DIR.glob(pattern))
    return tuple(sorted(names))


def test_overlay_new_path_has_zero_retired_layer_imports():
    """4.4a 停用刀：新路径零 import 多进程多宠退役层（T6）。"""
    offenders = []
    modules = _overlay_new_path_modules()
    assert "overlay_shell.py" in modules and "sprite_collision.py" in modules, (
        "新路径模块枚举失效（目录变动？），守卫清单必须非空"
    )
    for name in modules:
        for lineno, line in enumerate(_read(name).splitlines(), 1):
            stripped = line.strip()
            if not (stripped.startswith("from ") or stripped.startswith("import ")):
                continue  # 只查 import 语句，注释里的历史提及不算回潮
            for retired in RETIRED_MULTIPROCESS_MODULES:
                if re.search(rf"\b{retired}\b", stripped):
                    offenders.append(f"{name}:{lineno}: {stripped}")
    assert not offenders, (
        "overlay 新路径 import 了多进程多宠退役层模块（架构倒退）：\n"
        + "\n".join(offenders)
    )


def test_window_private_surface_frozen():
    """S2 收口成果：window 私有成员跨模块访问在以下文件中必须保持零命中。"""
    pattern = re.compile(r"(?:win|pet|window)\._[a-z]")
    offenders = []
    for rel in ("app.py", "agent_link/__init__.py"):
        for lineno, line in enumerate(_read(rel).splitlines(), 1):
            if pattern.search(line):
                offenders.append(f"{rel}:{lineno}: {line.strip()}")
    for path in sorted((PET_DIR / "context_menus").glob("*.py")):
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if pattern.search(line):
                offenders.append(f"context_menus/{path.name}:{lineno}: {line.strip()}")
    assert not offenders, "window 私有面回潮：\n" + "\n".join(offenders)


# —— 行数预算的意图与使用约定（给所有贡献者，含 AI 驱动）——
# 为什么有预算：window.py / modern_settings_dialog.py 这类文件膨胀到几千行后，
# 人和 AI 都难读难改、定位问题成本高、合并冲突频发。预算只是倒逼拆分的
# 「绊线」，本身不是目的，更不是红线。触发时的正确动作按优先级：
#   1. 首选：把新内容拆到独立模块/控制器（window.py 见 docs/WINDOW_PY_SPLIT_GUIDE.md）；
#   2. window.py 预算只下调。其它预算按各自的规则处理。
# 禁止的反向优化：靠压缩行宽/合并语句/删注释把行数硬塞回预算内——
# 那比超预算本身更伤维护性。

def test_window_py_line_budget():
    lines = len(_read("window.py").splitlines())
    assert lines <= WINDOW_PY_LINE_BUDGET, (
        f"window.py 涨到 {lines} 行（预算 {WINDOW_PY_LINE_BUDGET}）。"
        "预算只许下调。请将职责移入归属模块，窗口只留编排"
        "（docs/WINDOW_PY_SPLIT_GUIDE.md）。不要压行、合并语句或删注释。"
    )


def test_modern_settings_dialog_py_line_budget():
    lines = len(_read("modern_settings_dialog.py").splitlines())
    assert lines <= MODERN_SETTINGS_DIALOG_PY_LINE_BUDGET, (
        f"modern_settings_dialog.py 涨到 {lines} 行（预算 {MODERN_SETTINGS_DIALOG_PY_LINE_BUDGET}）。"
        "预算是防膨胀的绊线（文件太大则难读难改、合并冲突多、问题定位难），"
        "不是红线：新页面/新控件组优先拆出（控件库/布局编辑器/AI 设置页/"
        "主题 QSS 已是先例）；拆不动可校准预算到新实测值（带日期注释）并说明理由。"
        "请勿为达标压缩行宽/合并语句。"
    )


def test_app_shell_delegates_the_seven_service_clusters():
    from pet.app import AppShell
    from pet.services.balance import BalanceAssembly
    from pet.services.config_watch import ConfigWatchAssembly
    from pet.services.hotkeys import HotkeyAssembly
    from pet.services.island import IslandAssembly
    from pet.services.settings_process import SettingsProcessAssembly
    from pet.services.spawn import SpawnAssembly
    from pet.tray import TrayAssembly

    clusters = {
        TrayAssembly: ("_build_tray", "_install_tray_menu", "_refresh_tray_menu"),
        HotkeyAssembly: ("_install_global_hotkeys", "_apply_global_hotkeys", "_hotkey_screen_capture"),
        BalanceAssembly: ("show_balance", "_balance_worker", "_quiet_balance_refresh"),
        ConfigWatchAssembly: ("_install_config_watcher", "_on_config_change_debounced", "_teardown_config_watcher"),
        SettingsProcessAssembly: ("open_settings_process", "_poll_settings_process", "_consume_settings_command"),
        SpawnAssembly: ("spawn_pet", "clear_spawned_pets", "spawn_in_process_window", "_on_window_exit_requested"),
        IslandAssembly: ("_sync_dynamic_island", "_sync_island_collision", "_aggregate_pet_visible"),
    }
    shell = vars(AppShell)
    for owner, entry_points in clusters.items():
        assert owner in AppShell.__bases__
        assert shell.keys().isdisjoint(name for name in vars(owner) if not name.startswith("__"))
        for name in entry_points:
            assert name not in shell
            assert getattr(AppShell, name) is getattr(owner, name)


def test_c_line_structural_line_budgets():
    """4.5.0 C 线：主干骨架只许继续变薄。

    拆开后职责已经有唯一归属（services/、settings_domains/、screen_host/、chat/ 下的
    职责模块）；往骨架上继续加功能会重新制造上帝类。预算只是绊线：确实需要加时，
    先拆对应职责，再按实测校准常量并写明日期与理由，不许压行/合并语句/删注释。
    """
    budgets = {
        "app.py": APP_PY_LINE_BUDGET,
        "modern_settings_dialog.py": MODERN_SETTINGS_DIALOG_PY_LINE_BUDGET,
        "overlay_shell.py": OVERLAY_SHELL_PY_LINE_BUDGET,
        "chat/widgets.py": CHAT_WIDGETS_PY_LINE_BUDGET,
        "assistant/panel.py": ASSISTANT_PANEL_PY_LINE_BUDGET,
        "agent_link/__init__.py": AGENT_LINK_INIT_PY_LINE_BUDGET,
    }
    over = [
        f"{name}: {len(_read(name).splitlines())} > {budget}"
        for name, budget in budgets.items()
        if len(_read(name).splitlines()) > budget
    ]
    assert not over, (
        "4.5.0 C 线骨架超过行数预算：\n"
        + "\n".join(over)
        + "\n新职责先拆进对应职责模块（services/ / settings_domains/ / screen_host/ / chat/）；"
        "agent_link/__init__.py 的预算只下调。其余预算确需上调时须写明日期与理由并同步 AGENTS。"
        "禁止压行/合并语句/删注释达标。"
    )


def test_modern_settings_dialog_no_top_level_chat_import():
    """no-chat 打包变体 excludes=['pet.chat']：modern_settings_dialog 顶层若直接
    import pet.chat.*（如 ai_settings_page），产物运行时点「桌宠设置」会在模块
    导入期抛 ModuleNotFoundError，导致设置界面整体打不开（测试环境因 pet.chat
    齐全而全绿，属打包专属回归）。chat 依赖必须延迟到 include_ai 分支内的
    函数级 import，no-chat 时 include_ai=False 不触发。"""
    offenders = []
    for lineno, line in enumerate(_read("modern_settings_dialog.py").splitlines(), 1):
        if line[:1].isspace():
            continue  # 仅检查模块顶层（无缩进）import；函数内延迟 import 合法
        stripped = line.strip()
        if (stripped.startswith("from .chat")
                or stripped.startswith("from pet.chat")
                or stripped.startswith("import pet.chat")
                or stripped == "from . import chat"):
            offenders.append(f"modern_settings_dialog.py:{lineno}: {stripped}")
    assert not offenders, (
        "modern_settings_dialog 顶层 import pet.chat 回潮：no-chat 打包变体"
        "（excludes=['pet.chat']）运行时设置界面会打不开。chat 依赖须延迟到"
        " include_ai 分支内的函数级 import。\n" + "\n".join(offenders)
    )


def test_settings_widgets_orphan_cluster_guard():
    """孤儿簇（批6-7 拆分被上游合并静默回退的死文件）防再发：settings_widgets.py
    与 settings_styles*.qss 不允许「存在且零引用」态——要么已删除，要么被
    pet/ 内某模块 import/读取（read_text/QFile）。"""
    targets = (
        "settings_widgets.py",
        "settings_styles.qss",
        "settings_styles_dark.qss",
        "settings_styles_dark_browser.qss",
    )
    py_sources = [p.read_text(encoding="utf-8") for p in PET_DIR.rglob("*.py")]
    for name in targets:
        path = PET_DIR / name
        if not path.exists():
            continue  # 已删除：允许的终态
        needle = name[:-3] if name.endswith(".py") else name
        assert any(needle in src for src in py_sources), (
            f"{name} 存在但零引用——批6-7 孤儿簇回退态，须删除或恢复接线"
        )


# ------------------------------------------------- 设置控件库的分层与门面（4.5.0 F13）
# P2-12…14：``settings_widgets.py`` 曾是 1967 行的单项桶（基础控件 / 弹层 / 声明式行 /
# 页骨架 / 业务编辑器 5 类职责挤在一个文件里），改一个业务控件要在 2000 行里找落点。
# 现在实现按层落在 ``pet/settings/``：``primitives``（只依赖 Qt）→ ``popup`` →
# ``shell`` / ``editors``；``settings_widgets.py`` 变成**纯 re-export 门面**，既有调用方
# （pet/ 29 个模块 + tests/ 32 个用例文件）一行不改（拒绝条件：门面里留实现、
# primitives 依赖业务模块）。
SETTINGS_WIDGET_LAYERS = (
    "settings/primitives.py",
    "settings/popup.py",
    "settings/shell.py",
    "settings/editors/resources.py",
    "settings/editors/quick_launch.py",
)

#: 拆分那一刻的对外名字快照 = 原模块的 class/def/赋值 + 调用方真正从它取用的导入名。
#: 少了任何一个都是破坏兼容面（那 61 个调用方里任何一个都可能 import 它），要删名字
#: 必须在这里显式登记并同时改掉全部调用方。
SETTINGS_WIDGETS_PUBLIC_NAMES = frozenset({
    "AUDIO_NAME_FILTER", "BROWSER_CONTROL_SPEC", "BROWSER_CONTROL_STYLESHEET", "BrowserDoubleSpinBox",
    "BrowserSpinBox", "CONTENT_READING_MAX_WIDTH", "CUSTOM_ICON_SUFFIXES", "ClickSoundPackPicker",
    "CollapsibleGroup", "ColorPicker", "ColorSwatchButton", "DEFAULT_QUICK_LAUNCH_APPS",
    "IMAGE_NAME_FILTER", "ImagePreviewDrawer", "MasonryFlow", "MasonryImageCard", "MasonryLayout",
    "ModernSelect", "QuickLaunchEditor", "QuickLaunchItemRow", "ResourcePathPicker", "ResponsiveActionRow",
    "ResponsiveToggleActionRow", "SAVE_EXIT_TOOLTIP", "SETTINGS_DOMAIN_NAV", "SETTINGS_POPUP_OBJECT_NAME",
    "SETTINGS_POPUP_STYLESHEET", "SIDEBAR_ICON_SIZE", "SIDEBAR_MIN_WIDTH", "SIDEBAR_ROW_HEIGHT",
    "SettingRow", "SettingsCard", "SettingsDisclosureHeader", "SettingsMenuButton", "SettingsPopupAction",
    "SettingsPopupMenu", "SettingsSection", "SettingsSidebarPane", "SettingsTabContainer",
    "THEMED_ICON_REQUEST", "THEMED_ICON_ROLE", "ToggleSwitch", "_CurrentPageStack", "_DARK_POPUP_OVERRIDE",
    "_SettingsPageShell", "_draw_chevron", "_line_edit", "_section_description_label",
    "_system_dark", "_system_font_families", "_widget_dark", "configure_settings_action_popup",
    "fitted_application_icon", "refresh_settings_icons", "reveal_settings_row", "settings_popup_stylesheet",
    "settings_save_exit_button", "settings_sidebar_item", "sidebar_content_width", "vector_widget_icon",
})


def test_settings_widgets_is_a_pure_facade_over_the_layered_package():
    """门面零实现 + 公开名快照不丢 + 分层文件都在。

    判据不是"文件变短了"：``settings_widgets.py`` 里不许再有 class/def（实现必须住在
    ``pet/settings/`` 的 owning 模块里），而 ``__all__`` 必须是那份快照的超集。
    """
    for name in SETTINGS_WIDGET_LAYERS:
        assert (PET_DIR / name).is_file(), f"pet/{name} 缺失：分层文件被删了"
    tree = ast.parse(_read("settings_widgets.py"))
    offenders = [
        f"{type(node).__name__} {getattr(node, 'name', '?')}@{node.lineno}"
        for node in tree.body
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    assert not offenders, (
        "settings_widgets.py 只许是纯 re-export 门面，实现要住进 pet/settings/ 的 "
        "owning 模块：" + _offender_text(offenders)
    )
    exported = set()
    for node in tree.body:
        if (isinstance(node, ast.Assign)
                and getattr(node.targets[0], "id", "") == "__all__"):
            exported = {elt.value for elt in node.value.elts}
    assert exported, "settings_widgets.py 缺 __all__：兼容面就不再是一份可审查的清单"
    missing = sorted(SETTINGS_WIDGETS_PUBLIC_NAMES - exported)
    assert not missing, f"门面丢了这些公开名：{missing}"


def test_settings_primitives_never_import_business_modules():
    """``primitives`` 只依赖 Qt / 标准库。

    基础控件被每一个业务设置模块 import；它反过来 import 任何一个 ``settings_*``
    业务模块，都会把"改一个业务页"变成"动最底层控件"，并让分层重新长回环。
    """
    allowed = ("from __future__ import", "import os", "from pathlib import", "from PySide6")
    offenders = [
        f"settings/primitives.py:{lineno}: {stripped}"
        for lineno, stripped in _import_lines(PET_DIR / "settings" / "primitives.py")
        if not stripped.startswith(allowed)
    ]
    assert not offenders, (
        "pet/settings/primitives.py 只许依赖 Qt 与标准库（不 import 任何 settings_* "
        "业务模块）：" + _offender_text(offenders)
    )


# ------------------------------------------------------------ 子进程文本模式编码
# issue #410：``subprocess`` 文本模式不指定编码时按 ``locale.getpreferredencoding``
# （中文 Windows = GBK）解码，而 Node 系子进程（node / npm / pnpm / dsh）恒写
# UTF-8、Windows 控制台工具（powershell / taskkill）写控制台代码页。GBK 解 UTF-8
# 的中文或 ``→ ✔ ─`` 这类符号会在 ``_readerthread`` 里抛 UnicodeDecodeError——异常
# 只在线程里、调用方拿到 ``stdout=None``，"读不到输出"于是被当成"没有输出"。
# 所以 pet/ 下**每一处**文本模式子进程都必须显式声明解码口径；取什么值由各自的
# 接线用例盯着（Node 系 utf-8、控制台系系统代码页，两边都带 errors="replace"）。
def test_text_mode_subprocesses_declare_an_encoding():
    """文本模式子进程必须显式声明 encoding（issue #410 的机器判据）。

    先按字面量预筛（文本模式的调用必然出现 ``text=`` 或 ``universal_newlines``），
    只对候选文件做 AST：整棵 pet/ 全量 ast.parse 要 5.2 s，预筛后 0.3 s 量级。
    已知边界：把参数写成 ``**{"text": True}`` 的调用看不见（全树零处，别这么写）。
    """
    offenders = []
    for path in sorted(PET_DIR.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "text=" not in source and "universal_newlines" not in source:
            continue
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            if name not in {"run", "Popen", "call", "check_output", "check_call"}:
                continue
            keywords = {kwd.arg for kwd in node.keywords if kwd.arg}
            if not ({"text", "universal_newlines"} & keywords):
                continue
            if "encoding" not in keywords:
                offenders.append(f"{path.relative_to(PET_DIR).as_posix()}:{node.lineno}")
    assert not offenders, (
        "文本模式子进程没声明 encoding（issue #410：中文 Windows 按 GBK 解 UTF-8 "
        "输出，_readerthread 抛 UnicodeDecodeError、stdout 读回 None）：\n"
        + "\n".join(offenders)
    )


def test_about_to_quit_has_one_app_owner_and_six_service_hooks():
    from collections import Counter

    expected = Counter({
        "app.py": 1,
        "assistant/ai_settings.py": 1,
        "chat/exec_runtime.py": 1,
        "chat/service.py": 1,
        "frameseq_clip.py": 1,
        "island/dynamic_island.py": 1,
        "pet_sprite.py": 1,
    })
    actual = Counter()
    for path in PET_DIR.rglob("*.py"):
        source = path.read_text(encoding="utf-8-sig")
        if "aboutToQuit" not in source:
            continue
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            signal = node.func.value
            if node.func.attr == "connect" and (
                isinstance(signal, ast.Attribute) and signal.attr == "aboutToQuit"
                or isinstance(signal, ast.Call) and any(
                    isinstance(arg, ast.Constant) and arg.value == "aboutToQuit" for arg in signal.args)
            ):
                actual[path.relative_to(PET_DIR).as_posix()] += 1
        if path.name == "session_watcher.py":
            assert "aboutToQuit" not in {
                node.value for node in ast.walk(ast.parse(source))
                if isinstance(node, ast.Constant) and isinstance(node.value, str)
            }, "OS session watcher must not subscribe to ordinary Qt exit"
    assert actual == expected
