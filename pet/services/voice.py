# -*- coding: utf-8 -*-
"""语音（``voice`` 功能模块）的服务装配族 —— 进程级音频通道及其使用者。

4.5.0 C 线第一刀：从 ``pet/app.py`` 的 ``AppShell`` 迁出。

**这块职责现在归这里** —— 一个进程级音频通道（``VoiceChimeService``：合成 + 播放
+ 20s tick）以及**它的全部使用者**：

- 报时（``voice_chime_enabled``）；
- 节日语音（``_festival_speak_wanted``，判据在 festival 族）；
- 点击自言自语朗读（``_self_talk_speak_wanted`` / ``speak_self_talk`` / 语音预缓存）；
- 抽签语音（``_divination_speak_wanted``，判据在 divination 族）；
- 待办语音播报（``_todo_speak_wanted``，判据在 todo 族）；
- 助手回复朗读（``_chat_reply_voice_wanted`` / ``ChatReplyReader``）。

通道判据 ``_chime_wanted()`` 是上面六者的**并**：任一个要念，通道就得在；
``_sync_chime_service()`` 是它唯一的启停点，回复朗读器随通道同生共死。

**第二刀（同一分支）：并集与让位钩子不再反向读别的族。** 拆分前这条并集是通道
逐个点名另外三个族的私有判据（``_festival_speak_wanted`` / ``_divination_speak_wanted``
/ ``_todo_speak_wanted``）写出来的，让位钩子则直接摸 ``festival_service``——通道
因此知道了别人的内部结构。现在**每个使用者在自己的模块里登记**
（``CHIME_SPEAK_PREDICATES`` / ``CHIME_YIELD_HOOK``，见
``pet/services/chime_consumers.py``），本文件只剩聚合规则：并集怎么算、钩子往哪注入。
求值仍是同步现场调用，判据与钩子都还在原处，行为与信号时序不变。

**为什么归它**：这些能力的共同资产只有一条通道（一套 edge-tts/本地合成与播放）。
把「回复朗读」拆去 chat、把「点击自言自语」拆去别处，会让"通道什么时候可以释放"
这条判断被切成三份——正是拆分前 ``_chime_wanted`` 那段注释在防的事故形态（开关能
存、点了没声的死开关）。所以按**资产**（通道）而不是按**入口**（谁在用）划界；
而「谁要念」由使用者自己申报，通道不替它们记住。

**零行为变化**：方法体逐字节搬自 ``pet/app.py``，``self`` 仍是宿主 ``AppShell``；
唯一差异是个别方法体内相对 import 深度 +1。
"""
from __future__ import annotations

import logging
from pathlib import Path

from .. import feature_activation as feature_activation_mod
from ..voice import self_talk as self_talk_voice
from ..voice.chime_service import VoiceChimeService
from . import chime_consumers


class VoiceAssembly:
    """语音通道与朗读使用者的装配面（``AppShell`` 的基类之一）。"""

    #: 本族对「通道该不该存在」的两条贡献（点击自言自语朗读 / 助手回复朗读）。
    #: 其余使用者（节日语音、抽签语音、待办播报）在各自的模块里登记同名属性，
    #: 通道只执行并集——见 ``pet/services/chime_consumers.py``。次序 30/60 与拆分前
    #: ``_chime_wanted`` 的 ``or`` 链逐位一致（报时自带开关在链首，节日 20，抽签 40，
    #: 待办 50）。
    CHIME_SPEAK_PREDICATES = ((30, "_self_talk_speak_wanted"),
                             (60, "_chat_reply_voice_wanted"))

    def assemble_voice(self) -> None:
        """在 ``AppShell.__init__`` 的字段区装配本族：通道槽 + 回复朗读器槽，按判据懒建。

        两段顺序与拆分前逐行一致（先通道、后朗读器），因为朗读器把通道的占用判据
        （``_chat_reply_channel_idle``）当注入参数。
        """
        # 语音报时：进程级单例（多窗共用调度器）。默认关闭（2026-09-19 起，
        # 主动打扰型功能改由用户显式开启）→ 启动不创建；开启后跑 20s tick，
        # 设置关闭后 stop 并释放。edge-tts 合成在后台线程，
        # 播放与气泡走 GUI 线程（QtMultimedia + win.show_bubble）。
        self.voice_chime_service = None
        if self._chime_wanted():
            self._ensure_chime_service()
        # 助手回复朗读：只是音频通道的一个使用者（不新起通道），默认关。
        # 关着时不建对象、不订阅 ChatService、不建定时器（与 v4.3.0 行为一致）。
        self.chat_reply_reader = None
        if self._chat_reply_voice_wanted():
            self._ensure_chat_reply_reader()

    def _chime_wanted(self) -> bool:
        # 报时自身开启，或节日语音 / 点击自言自语朗读 / 抽签语音 / 待办语音播报 /
        # 助手回复朗读需要这条音频通道（六者共用一套合成与播放，因此"通道是否存在"
        # 取决于其中之一是否需要）。
        # 并集由各使用者**在自己的模块里登记**（``CHIME_SPEAK_PREDICATES``），这里只
        # 执行聚合规则：通道不再点名别的模块的谓词，改一个使用者的判据不必回来改这里。
        # 语音模块未激活：整条通道不建——其它模块的「念出来」是语音提供的可选
        # 增强，模块没了增强自然失效（文字照出）。
        if not feature_activation_mod.is_active("voice"):
            return False
        if bool(self.config.get("voice_chime_enabled", False)):
            return True
        for predicate in chime_consumers.speak_predicates(self):
            if predicate():
                return True
        return False

    def _ensure_chime_service(self):
        """懒创建语音报时服务（报时 / 手动触发 / 节日语音播报共用）。"""
        if getattr(self, "voice_chime_service", None) is None:
            service = VoiceChimeService(self)
            # 让位钩子：报时每次到点前先问「本分钟让不让位」。用钩子而非让节日去
            # "抢"通道，是为了与两个 QTimer 的触发先后解耦。钩子由需要让位的那一族
            # 自己登记（``CHIME_YIELD_HOOK``）：通道只负责注入，它不知道是谁在回答。
            service.yield_slot = chime_consumers.yield_hook(self)
            self.voice_chime_service = service
        return self.voice_chime_service

    def _chime_consumers_changed(self) -> None:
        """某个使用者的「要不要念」变了 → 通道整体重同步。

        使用者只陈述事实（我这一族的开关变了），要不要起/停通道、要不要连带走
        回复朗读器，是通道自己的收口决定——那段顺序只写一份，在
        ``_sync_chime_service``。这里是同步调用而不是排队：保存设置后立刻收敛的
        语义依赖它当场生效（``_sync_festival_service`` 的末尾、也是唯一调用点）。
        """
        self._sync_chime_service()

    def _sync_chime_service(self) -> None:
        """按配置启停语音报时服务（以及共用通道的回复朗读）；关闭时释放服务对象。"""
        if self._chime_wanted():
            service = self._ensure_chime_service()
            if service.is_running():
                # 已在运行：设置保存只刷新配置，不重置 20s tick。
                service.apply_config()
            else:
                service.start()
            # 回复朗读随通道同生共死：开则建（并订阅），关则先摘订阅。
            if self._chat_reply_voice_wanted():
                self._ensure_chat_reply_reader()
            else:
                self._release_chat_reply_reader()
        else:
            # 顺序有意：先摘订阅再停通道，收口期不会有新句子进队列。
            self._release_chat_reply_reader()
            if getattr(self, "voice_chime_service", None) is not None:
                try:
                    self.voice_chime_service.stop()
                except Exception:
                    logging.exception("停止语音报时服务失败")
                self.voice_chime_service = None

    def _self_talk_speak_wanted(self) -> bool:
        """点击自言自语朗读是否开启——它同样复用报时服务的音频通道。

        ``self_talk_speak_enabled`` 与 ``click_show_self_talk`` 都在
        ``pet_profiles.PER_PET_KEYS`` 里（**每宠键**）：真值在各自的 slot 档案，
        主配置那份只是 slot0 兜底。读主配置会让"设置页明明打开了、运行期看不到"
        ——音频通道根本不建，点击静默无声、连一行日志都没有（v4.3.3 用户实测：
        设置里勾着「点击台词朗读」，`config-slot-0.json` 也有值，就是不朗读）。
        """
        # 语音模块未激活：朗读是语音提供的增强，文字台词不受影响
        if not feature_activation_mod.is_active("voice"):
            return False
        for cfg in self._self_talk_voice_configs():
            try:
                speaks = bool(cfg.get("self_talk_speak_enabled", False))
                shows = bool(cfg.get("click_show_self_talk", False))
            except Exception:  # noqa: BLE001 - 单个视图读失败不该拖垮通道判据
                continue
            if speaks and shows:
                return True
        return False

    # ------------------------------------------------- 功能门控（助手回复朗读）
    def _chat_reply_voice_wanted(self) -> bool:
        # 默认关（主动打扰型功能）：关着时不建通道、不订阅、不建定时器，
        # 行为与 v4.3.0 完全一致。voice/chat 任一模块未激活都不建对象、
        # 不订阅（与门控「模块关了不建对象」的口径一致；朗读落点在 voice
        # 层的 ensure_audio_channel 另有一闸）。
        if not (feature_activation_mod.is_active("voice")
                and feature_activation_mod.is_active("chat")):
            return False
        return bool(self.config.get("chat_reply_voice_enabled", False))

    def _ensure_chat_reply_reader(self):
        """懒创建回复朗读器（进程级单例：多窗共用一份「回复完成」订阅）。"""
        if getattr(self, "chat_reply_reader", None) is None:
            from ..chat_reply_voice import ChatReplyReader

            reader = ChatReplyReader(
                speak=self._speak_chat_reply,
                channel_idle=self._chat_reply_channel_idle,
                enabled=self._chat_reply_voice_wanted,
            )
            reader.start()
            self.chat_reply_reader = reader
        return self.chat_reply_reader

    def _release_chat_reply_reader(self) -> None:
        """先摘订阅、再由调用方停通道：收口期不再往队列里塞新句子。"""
        reader = getattr(self, "chat_reply_reader", None)
        if reader is None:
            return
        self.chat_reply_reader = None
        try:
            reader.stop()
        except Exception:
            logging.exception("停止助手回复朗读失败")

    def _chat_reply_channel_idle(self) -> bool:
        """注入给朗读器的通道占用判据。

        通道可能尚未创建（报时等全关、只有回复朗读要用）：此时返回 True，让
        ``_speak_chat_reply`` 走 ``ensure_audio_channel`` 懒创建，而不是让第一句
        凭空丢掉。
        """
        service = getattr(self, "voice_chime_service", None)
        if service is None:
            return True
        try:
            return bool(service.channel_idle)
        except Exception:
            logging.exception("读取音频通道空闲状态失败")
            return True

    def _speak_chat_reply(self, sentence: str) -> bool:
        """把一句回复送进音频通道。

        口径与「点击自言自语朗读」一致：``respect_quiet=False``——这是对用户刚发出
        那条消息的回应，属于交互应答，不该在免打扰期间被静默丢弃。
        """
        service = self.ensure_audio_channel()
        if service is None:
            return False
        return bool(service.speak(sentence, log_tag="回复朗读", respect_quiet=False))

    def ensure_audio_channel(self):
        """对外暴露的音频通道（节日提醒语音 / 每日一签复用报时服务的合成与播放）。

        通道可能是**为本次调用才懒创建**的（报时、节日语音、点击朗读都关着，只有
        抽签语音一路要用它），此时服务里的 ``_cfg`` 还是模块默认值——合成后端、
        回退开关、音量都按默认走，用户选的本地后端与音量被无视（真事故：只开抽签
        语音 + 选 SAPI + 关回退 + 音量 0，抽签语音照旧联网 edge 合成、按默认音量出声）。

        未在运行就先补读一次用户配置（与 ``speak_self_talk`` 同一条做法），收在这一
        处是为了不必让每个调用方各自补读。运行中的通道由 ``_sync_chime_service`` 在
        保存时刷新，不在这里重读：重读会清掉报时那一组预合成占位。
        """
        if not feature_activation_mod.is_active("voice"):
            # 语音模块未激活：通道不存在（调用方全部按 None 降级：只出文字/气泡）
            return None
        channel = self._ensure_chime_service()
        if channel is not None and not channel.is_running():
            channel.apply_config()
        return channel

    def audio_channel(self):
        """进程内唯一的语音音频通道（**只读**：不存在就返回 None，绝不懒创建）。

        与 :meth:`ensure_audio_channel` 的唯一区别是"要不要为这次调用把通道建起
        来"：只是**问一句**「现在有没有人在念」（动作音效让路，见
        ``pet/action_sound_wiring.speech_channel_busy``）时，为这一问凭空起一套
        合成后端/播放器是不可接受的副作用——没开语音的用户不该因此多一个后端。
        """
        return getattr(self, "voice_chime_service", None)

    def self_talk_voice_file(self, text: str) -> Path | None:
        """预缓存台词音频的查找路径；没有就返回 None。

        键与产出侧是**同一个实现**（``self_talk_voice.find_audio`` → ``cached_audio``
        → ``cache_path_for`` / ``cache_path``），查找顺序：当前配置（合成后端 + 音色
        + 语速）解析出的 flavor 缓存 → 经典文本缓存
        ``<配置目录>/self_talk_voice/<md5(文本)[:16]>.<扩展名>``（外部产出脚本那条
        兼容来源）。刻意放配置目录而不是仓库 assets —— 它属于用户数据（换资源包/
        更新不该丢），与报时缓存 voice_chime_cache 同级。

        分成两份实现曾经是隐患：算法漂移没有交叉测试兜着，表现只有"声音怎么变了"；
        只按文本命键则是"试听换了新声音、点击台词还是旧声音"。
        """
        directory = getattr(getattr(self, "config", None), "dir", None)
        if directory is None:
            return None
        return self_talk_voice.find_audio(directory, text, self.config)

    def speak_self_talk(self, text: str = "", *, log_tag: str = "点击自言自语") -> bool:
        """自言自语朗读：把同一句话送进报时服务的音频通道。

        优先播预缓存的本地文件（零延迟、断网可用）；没有缓存才回落到在线合成。

        ``log_tag`` 是**播放记录里的来源标签**，必须由调用方给准：本方法是点击
        链路与周期链路共用的那一脚（``window_alerts.speak_click_self_talk`` /
        ``voice/self_talk.speak_periodic_self_talk``），周期那一拍若沿用默认值就会
        在日志里写成"点击"——#347 用户实测的"一段会话 11 条播放记录全是点击、
        周期气泡 0 条"有一半是这个标签造成的观感。默认值仍是老字面量，于是
        overlay 壳（直接注入裸方法、只传一句文本）与点击链路的日志逐字不变。

        与 ``say_now`` 同理，通道可能是为本次点击才懒创建的（例如报时关着、
        只想要点击出声），此时服务里的 ``_cfg`` 还是模块默认音色；未在运行就
        先 ``apply_config()`` 读一次用户配置，才能用上选定的音色/语速/音量。

        返回 False 仅表示文本为空或通道不可用；合成/播放失败只记日志——气泡由
        调用方照常展示，"看得见听不见"好过"点一下什么都不发生"。
        """
        stripped = str(text or "").strip()
        if not stripped:
            return False
        try:
            channel = self.ensure_audio_channel()
        except Exception:
            logging.exception("获取音频通道失败，%s仅出气泡", log_tag)
            return False
        if channel is None:
            return False
        cached = self.self_talk_voice_file(stripped)
        if cached is not None:
            try:
                if channel.play_file(str(cached), log_tag=log_tag):
                    # 落一条日志：本地播报与"偷偷回落到在线合成"必须能分辨，
                    # 否则文件名对不上时只会表现为"声音怎么变了"却查不出原因。
                    logging.getLogger("dsh-pet-standalone").info(
                        "%s：播放预缓存台词 %s（本地，不走网络）", log_tag, cached.name)
                    return True
            except Exception:
                logging.exception("本地台词播放失败，回退在线合成：%s", cached.name)
        try:
            # 运行中的通道配置由 _sync_chime_service 在保存时刷新；未运行才需补读。
            if not channel.is_running():
                channel.apply_config()
            # 交互应答显式豁免免打扰（issue #208：点了就要有回应，与点击台词气泡
            # 同口径）；提醒类播报用 speak() 的默认值，免打扰期间静音。
            channel.speak(stripped, log_tag=log_tag, respect_quiet=False)
        except Exception:
            logging.exception("%s语音播报失败", log_tag)
            return False
        return True

    def precache_self_talk_voice(self, reason: str = "") -> bool:
        """把还没有本地音频的点击台词（含点击动画绑定台词）交给后台补齐。

        合成走「设置 → 语音报时」同一条链路（``pet/tts`` 注册表 + 同一音色），所以
        试听能出声就等于这里能生成；本机可选的自建 TTS 服务只由 ``DSH_PET_TTS_URL``
        覆盖，不在线会自动落回注册表。为什么必须后台：一句在线合成要几秒（自建服务
        更慢），保存设置或点击那一刻同步做必然卡顿。开关
        ``self_talk_voice_precache_enabled`` 默认关闭——开一次要在本机写几十个音频
        文件，不开的用户不该付这笔合成开销。

        返回是否真的起了新一轮。开关关着返回 False（一个请求都不发）；上一轮没跑完
        也返回 False，但这次请求会被记为**待处理快照**，当前批结束后按它补跑一轮
        （合成期间追加的台词不会错过这一轮）。
        """
        if not self_talk_voice.enabled(self.config):
            # 关着时连每宠名单都不读：slot 档案的读取不该为关掉的功能付费。
            return False
        if not feature_activation_mod.is_active("voice"):
            # 语音模块未激活：不发起任何后台合成
            return False
        try:
            started = self_talk_voice.start_precache(
                self.config, configs=self._self_talk_voice_configs())
        except Exception:
            logging.exception("启动台词语音预缓存失败（不影响点击朗读）")
            return False
        if started:
            logging.getLogger("dsh-pet-standalone").info(
                "已开始后台预缓存台词语音%s", f"（{reason}）" if reason else "")
        return started

    def _self_talk_voice_configs(self) -> list:
        """每只活跃宠的配置视图（台词名单 ``self_talk_texts`` 是每宠键，按 slot 读）。

        两条拓扑各自的"该宠此刻真正在用的那份视图"，不另造读取口径：

        - legacy：逐窗 ``PetInstance.config``（``SlotRoutedConfig``，每宠键路由到
          该 slot 档案）；
        - overlay：子宠是 sprite、没有 PetInstance，视图只有壳的 ``_sprite_config``
          给得出（主 sprite 也是这条，slot0 档案）。

        拿主配置统一读会让 slot≠0 的宠在别人的名单上生成，点击时命中不到缓存、
        悄悄回退在线合成（音色变成另一个人）。
        """
        overlay = getattr(self, "_overlay_shell", None)
        all_sprites = getattr(overlay, "_all_sprites", None)
        sprite_cfg = getattr(overlay, "_sprite_config", None)
        if callable(all_sprites) and callable(sprite_cfg):
            return [sprite_cfg(sprite) for sprite in all_sprites()]
        # ``_instances`` 是底层表（``instances`` 只是它的 property）：``__new__``
        # 造出来的测试桩没有这张表，读不到时当作"没有活跃宠"。
        return [inst.config for inst in getattr(self, "_instances", ())]
