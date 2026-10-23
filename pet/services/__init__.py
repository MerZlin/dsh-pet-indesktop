# -*- coding: utf-8 -*-
"""``AppShell`` 的服务装配族（4.5.0 C 线第一刀）。

拆分前 ``pet/app.py`` 用 5419 行同时装着「应用生命周期」「每窗容器」「进程级外壳」
和**十几个服务的装配**。这一刀只切最后一块：按服务归属落成每服务一个基类模块，
``app.py`` 保留生命周期（``start`` / ``aboutToQuit`` 的启停顺序、``_on_about_to_quit``
的分段释放）与注册表（``class AppShell(...)`` 的基类列表）。

| 模块 | 拥有的服务 | 判据（模块闸 ∧ 行为键） |
| --- | --- | --- |
| ``todo.py`` | ``TodoReminderService`` + 待办面板引用 | ``todo`` ∧ ``todo_reminder_enabled`` |
| ``festival.py`` | ``FestivalReminderService`` | ``festival`` ∧ ``festival_reminder_enabled`` |
| ``voice.py`` | ``VoiceChimeService``（进程级音频通道）+ ``ChatReplyReader`` + 台词语音 | ``voice`` ∧ 六个使用者之一 |
| ``divination.py`` | ``DivinationService`` | ``divination`` ∧ ``normalize_divination_config()["enabled"]`` |
| ``dream.py`` | ``DreamScheduler``（chat 驻留线程） | ``chat`` ∧ 本进程启用聊天 |
| ``scheduler.py`` | ``SchedulerService``（Personal Agent v3 定时任务内核）+ 待办 tick 接管 | ``scheduler_enabled``（D15 默认关，开关在任务面板） |

**为什么是基类而不是参数化的装配对象**：这些装配体读的是同一个宿主上的状态
（``self.config`` / ``self._instances`` / ``self._overlay_shell``），而且彼此之间有
真实的判据引用（通道判据要问另外三个模块「要不要念」）。本刀的口径是**零行为
变化**：方法体逐字节搬出、``self`` 仍是宿主，于是"谁拥有这块职责"变成文件级的
事实，而调用链一个字节都不用动。把依赖改成显式参数（``self`` → ``shell``）是下一
刀，届时才能连调用点一起搬走——那会改调用面，不属于本刀。

**装配钩子各自独立命名**（``assemble_todo`` / ``assemble_scheduler`` /
``assemble_voice`` / ``assemble_festival`` / ``assemble_dream``）：多个基类共用同一个
方法名会互相遮蔽，调用点也读不出装的是谁。

**scheduler 是第二刀（合流产物）**：Personal Agent v3 从 C 线之前切出，以旧内联形态
在 ``app.py`` 里加了整套调度器服务；合流时按同一口径落进 ``scheduler.py``，不复活
内联形态。它的判据是 ``scheduler_enabled``（不进功能模块激活集），装配钩子插在
``assemble_todo`` 之后——调度器要接管待办 tick，待办服务必须先建好。

**未解耦清单（留给下一刀）**：

1. ``VoiceAssembly._chime_wanted`` 反向读 festival / divination / todo 三个族的
   speak 判据——通道是共享资产，判据天然是"或"关系；
2. ``FestivalAssembly._sync_festival_service`` 末尾调用 ``_sync_chime_service``；
3. ``VoiceAssembly._ensure_chime_service`` 注入的让位钩子读 ``festival_service``。

三者都是**运行期只读配置**的窄耦合，改成显式注册/回推会把"保存设置后立刻收敛"
变成异步，风险大于收益，故本刀原样保留。
"""
