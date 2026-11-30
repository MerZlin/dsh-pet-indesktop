"""Clip switching and shared decode lifecycle for the legacy PetWindow."""

from __future__ import annotations

import logging

from PySide6.QtCore import QRect, QTimer

from . import clip_protocol

logger = logging.getLogger(f"{__package__}.window")

# 动画启动被拒（movie.start() 返回 False，如 imageio_ffmpeg 被杀毒软件隔离/clip 已 cleanup）时的降级策略：
# 回退到上一个可播放动画/待机，并安排稍后重试被拒动画（B7 审查 P1-1）。
# 重试有次数上限：病态 reader 永不退出时不再无限重试，避免 GUI 反复同步解码。
_SWITCH_RETRY_DELAY_MS = 1500
_SWITCH_RETRY_MAX = 8


class WindowPlaybackMixin:
    """Operate on window-owned clips and timers without a second Qt receiver.

    Calls run on the window's Qt thread. The host supplies current animation
    and behavior state, rendering and completion hooks. Retry and fan-out
    bookkeeping stay on that same host for the existing method and test seams.
    """

    def _init_decode_fanout(self, broker_facade) -> None:
        # 批5.3：ProcessShell 注入的共享解码 hook（DecodeFanoutHub，替代原
        # P3 BrokerFacade；默认 None = hub 关，窗口全部 broker 分支 no-op，
        # 与历史行为逐位一致）。
        self._broker_facade = broker_facade
        # 已注册的 shareable 会话身份 (name, movie)（终审 P1-2）：收尾按
        # 「注册时的身份」而非「当下开关」——运行期 hub 停用后
        # _broker_shareable() 变 False，若按当下开关判定，收尾会被跳过，
        # 发布 session 残留到 shutdown。
        self._broker_registered: tuple | None = None

    def _init_switch_retry(self) -> None:
        # 动画启动被拒（start() 返回 False）时的回退与重试状态（B7 审查 P1-1）：
        # _pending_switch 记录被拒动画名，_switch_retry_timer 稍后重试；
        # 重试有次数上限，避免病态 reader 永不退出时无限重试。
        # _pending_switch_link 标记待重试是否来自 Agent 联动请求：重试绑定
        # 目标动画身份与请求来源——无关动画的成功切换不吞掉待重试；Agent
        # 回到 idle 只取消联动来源的重试（B7 复审 R2）。
        self._pending_switch: str | None = None
        self._pending_switch_link = False
        self._switch_retry_count = 0
        self._switch_retry_timer = QTimer(self)
        self._switch_retry_timer.setSingleShot(True)
        self._switch_retry_timer.setInterval(_SWITCH_RETRY_DELAY_MS)
        self._switch_retry_timer.timeout.connect(self._on_switch_retry_timeout)

    def _broker_active(self) -> bool:
        """fan-out 是否参与本窗口：facade（DecodeFanoutHub）注入且启用。
        批5.3 起共享解码与碰撞角色解耦（不再骑 collision_enabled QLocal 通道）。
        默认关 = False。"""
        facade = getattr(self, '_broker_facade', None)
        if facade is None or not bool(getattr(facade, 'enabled', False)):
            return False
        return True

    def _broker_shareable(self, name) -> bool:
        """可共享判定（设计 §3.1）：name ∈ self.idles（列表成员测试）且 hub 启用。"""
        return self._broker_active() and name in self.idles

    def _broker_register(self, name, movie) -> None:
        """shareable movie 即将 start() 前调用：facade 按源存活/速度匹配
        分流 publish/feed。失败不影响本地播放。

        终审 P1-2：注册成功（非 'local'）时记录身份 (name, movie)，收尾
        （_broker_unregister）按身份执行，不再依赖当下开关状态。注册前若
        残留上一次未收尾的注册（异常路径），先按身份收尾再注册新轮。"""
        if not self._broker_shareable(name):
            return
        facade = self._broker_facade
        if self._broker_registered is not None:
            prev_name, prev_movie = self._broker_registered
            if prev_name != name or prev_movie is not movie:
                self._broker_unregister(prev_name, prev_movie, natural=False)
        try:
            role = facade.shareable_start(name, movie)
        except Exception:
            logging.exception('broker shareable_start 异常，回退本地: %s', name)
            return
        if role != 'local':
            self._broker_registered = (name, movie)

    def _broker_unregister(self, name, movie, natural: bool) -> None:
        """shareable movie 停播/自然播完：通知 facade 解注册。

        natural 透传给 shareable_end——hub 据此区分打断/自然结束（F2：自然
        圈末解散不 handover，走 draining 自愈；打断保留原 handover 语义）。
        幂等；broker 关时 no-op。

        终审 P1-2（=DS 终审 P2-1）：收尾资格看「本窗口是否注册过该
        (name, movie)」，不看当下 _broker_shareable()——运行期 hub 停用
        或 detach 后门控已变，按当下判定会让已建立的
        发布 session/订阅永远收不到收尾。"""
        registered = self._broker_registered
        if registered is None:
            return
        reg_name, reg_movie = registered
        if reg_name != name or reg_movie is not movie:
            return
        self._broker_registered = None
        facade = getattr(self, '_broker_facade', None)
        if facade is None:
            return
        try:
            facade.shareable_end(name, movie, natural=natural)
        except Exception:
            logging.exception('broker shareable_end 异常: %s', name)

    def detach_decode_sessions(self) -> None:
        """本窗收尾：按注册身份收尾 broker 会话并摘掉素材的发布/订阅钩子。

        4.4a 起本方法只做共享解码侧收尾（原 CollisionClient.detach 的碰撞
        会话解绑随多进程多宠退役层删除）：
        先按注册身份收尾当前 movie 的 broker 会话（unbind 为 no-op，hub 无会话
        可绑；收尾由 _broker_unregister 驱动，不先收尾则运行期关闭后发布
        记录残留到 shutdown），再 facade.unbind()，最后摘掉当前 movie 的
        发布/订阅钩子，避免 broker 停用期间复用旧 clip（同素材重播/回退）
        时误用上一轮的 sink/feed。正在 stream 的 feed 由 movie 的 stop/
        自然结束收尾（reader 的 finally 必 close feed session），此处不
        打断播放。
        """
        movie = getattr(self, 'movie', None)
        if movie is not None:
            self._broker_unregister(self.anim, movie, natural=False)
        facade = getattr(self, '_broker_facade', None)
        if facade is not None:
            try:
                facade.unbind()
            except Exception:
                pass
        if movie is not None:
            try:
                movie._publish_sink = None
            except Exception:
                pass
            try:
                movie._feed_source = None
            except Exception:
                pass

    @staticmethod
    def _clear_park(movie) -> None:
        """要求 movie 的下一次 ``start()`` 走 fresh start（清圈末软停驻留）。

        走播放器声明的能力面 ``clip_protocol.ParkClearable``：驻留标记是播放器
        自己的实现选择，窗口按字段名直接写会在改名后静默失效（动画从圈边界
        续播而非帧 0）。没有这个面的播放器（GifClip/帧序列/测试替身）本来
        就没有驻留，跳过即正确。
        """
        if isinstance(movie, clip_protocol.ParkClearable):
            movie.clear_park()

    @staticmethod
    def _clear_display_slot(movie) -> None:
        """清空 movie 的显示槽（切走后释放原生位图；纯内存优化）。

        走 ``clip_protocol.ClearableDisplayClip`` 而不问"有没有这个方法"：
        能力面是唯一声明处，替身只需要实现自己真有的那一面。
        """
        if isinstance(movie, clip_protocol.ClearableDisplayClip):
            movie.clear_display_frame()

    def _connect_movie(self, name: str, movie) -> None:
        """按需连接 clip 信号（懒加载）：同一动画只连接一次。

        兜底说明：主线程被阻塞导致队列溢出、最后一帧被丢弃时，
        frameChanged 永远到不了末尾帧；finished 信号保证动画链一定继续。
        """
        if name in self._connected_movies:
            return
        movie.frameChanged.connect(lambda n, name=name: self._on_frame(name, n))
        movie.finished.connect(lambda name=name: self._on_clip_finished(name))
        self._connected_movies.add(name)

    def _switch(self, name: str, _link_request: bool = False) -> bool:
        """切换到指定动画（链式模型：全部一次性播放）。

        若目标动画启动被拒绝（movie.start() 返回 False，如 imageio_ffmpeg 被杀毒软件隔离/clip 已 cleanup），
        执行明确降级（_switch_fallback）：回退到上一个可播放动画/待机并安排
        稍后重试——绝不留下「anim 已切换但 movie 未在播」的停滞态
        （B7 审查 P1-1）。

        返回 bool：True=目标动画已实际启动；False=被拒绝并已降级。调用方
        （尤其移动路径 _try_move）必须据返回值决定是否继续，绝不能把
        「anim 已切换」当成「播放已成功」（B7 复审 R2）。

        _link_request：本次请求是否来自 Agent 联动（决定失败重试的取消语义，
        B7 复审 R2：Agent 回到 idle 时只取消联动来源的待重试）。
        """
        self._cancel_move()
        filter_switch = getattr(self, '_effects_filter_switch', None)
        if callable(filter_switch):
            name = filter_switch(name)
        if name not in self.lib.names():
            # DLC/同路径换角色守卫：目标动画名不在当前素材库（写死名直传路径
            # 的兜底，如余额档位/唱歌动画）。判失败返回，绝不让 lib.movie(name)
            # 的 KeyError 崩进 GUI 线程；池化消费路径本就预过滤，不受影响。
            logger.warning("动画 %r 不在当前角色素材库，跳过本次切换", name)
            return False
        prev_anim = self.anim
        prev_movie = self.movie
        prev_click_hold = self._click_hold
        prev_bounds = self._collision_local_bounds
        # 共享解码：离开上一个可共享素材（idle 类）时通知 facade 解注册——
        # natural=_ended_fired（自然播完/打断切走均透传，hub 据此区分：
        # 自然圈末解散走 F2 draining，不加 abort/浪费 spawn）。
        # 终审 P1-2：不按当下 _broker_shareable() 门控——运行期关碰撞后开关
        # 已变，门控会让已注册的会话收不到收尾；是否收尾由 _broker_unregister
        # 按注册身份判定。
        if prev_movie is not None:
            self._broker_unregister(prev_anim, prev_movie,
                                    natural=bool(self._ended_fired))

        self.anim = name
        # 点击回应动画播放中持有让路闸门；切到非点击动画即视为点击结束。
        # （单一事实来源：_click_hold 随当前 anim 同步，覆盖所有切换路径，
        # 避免"点击动画被拖拽/移动打断后 _click_hold 残留"导致闸门泄漏。）
        self._click_hold = name in self.clicks
        pp = getattr(self, 'predictive_prewarm', None)
        if pp is not None:
            pp.begin_anim(name)
        # 切动画：稳定边界优先从缓存复原（播过的动画并集是确定的），
        # 没播过的才归零重长——轮换回来不再每圈从零漂移。复原拷一份
        # （QRect 值语义假象：直接赋同一对象会被就地修改反向污染缓存）。
        cached_bounds = self._collision_bounds_cache.get(name)
        self._collision_local_bounds = (
            QRect(cached_bounds) if cached_bounds is not None else None
        )
        movie = self.lib.movie(name)
        self._connect_movie(name, movie)
        self.movie = movie
        # 批11：切换动画时按当前门控同步解码节流（在 start() 之前——start
        # 里会用 _timer_interval 重设 QTimer interval）。clip 实例被库缓存
        # 复用，上次播放遗留的 divisor 必须在此对齐当前门控，否则切到闲置
        # 动画时可能以错误的节流状态开播最多一帧。
        self._sync_movie_throttle(self._idle_reduction_active())
        movie.stop()
        # _switch 切动画必须从头播：stop() 若触发圈末软停驻留，start() 会走
        # 续圈路径直接返回、不重置 queue/frame_index，导致动画从圈边界继续而非
        # 帧 0。此处显式清驻留（播放器声明的控制口，见 _clear_park），保证
        # start() 走 fresh start。
        self._clear_park(movie)
        movie.jumpToFrame(0)
        # ``set_playback_speed`` 是 ClipProtocol 核心成员（本方法上面已直读 stop/
        # jumpToFrame、下面直读 start）：同一个对象上不该只对这一个成员做探测。
        movie.set_playback_speed(self.playback_speed)
        # 批11-B1：把回收阈值推到本 clip（start 前生效；幂等，clip 被库缓存复用）。
        self._push_recycle(movie)
        self._ended_fired = False
        self._rebuild_frame()
        # 共享解码：shareable（idle 类）素材 start() 前注册——facade 按源存活/
        # 速度匹配分流 publish/feed；非 shareable/关 = no-op。
        self._broker_register(name, movie)
        if movie.start() is False:
            # 启动被拒：先撤销刚注册的 broker 会话（movie 未真正起播），再降级
            self._broker_unregister(name, movie, natural=False)
            self._switch_fallback(
                prev_anim, prev_movie, prev_click_hold, prev_bounds, name,
                is_link=_link_request,
            )
            return False
        # 动作音效（issue #344 / D 表 #344a）：**真的**起播之后才通知——被拒的那一次
        # 不算起播（否则白响一声还吃掉该段 8 秒冷却，与 `PetSprite.bind_clip` 同一条纪律）。
        notify = self.on_clip_started
        if callable(notify):
            notify(name)
        # 批12（A1，复审修订）：切走成功 —— 旧 clip 不再是显示对象，清空其
        # 显示槽（~1.84MB/段原生位图）。park 续圈不切窗不经此处；hold 路径
        #（不切走）绝不清——窗口是唯一权威显示判定（REVIEW_batch12 P1-1）。
        if prev_movie is not None and prev_movie is not movie:
            self._clear_display_slot(prev_movie)
        # 启动成功：仅当待重试的正是本动画时才清除待重试状态——重试绑定
        # 目标动画身份，无关动画的成功切换不得吞掉其他动画的待重试
        # （B7 复审 R2）。
        if self._pending_switch == name:
            self._pending_switch = None
            self._pending_switch_link = False
            self._switch_retry_count = 0
            self._switch_retry_timer.stop()
        # 动画切换是让路闸门的唯一事实来源之一：点击动画开始播放时持有、
        # 播完（_on_anim_ended 切走）时释放，覆盖所有早期返回路径。
        self._update_interaction_hold()
        return True

    def _switch_fallback(self, prev_anim: str, prev_movie, prev_click_hold: bool,
                         prev_bounds, requested: str, is_link: bool = False) -> None:
        """动画启动被拒绝时的明确降级：恢复可播放状态 + 安排稍后重试。

        优先恢复上一动画（其 clip 仍在播则原样继续，已停则从首帧重播）；
        上一动画不可用（无上一动画、或与目标同 clip 同样被拒）时回退到
        可播放 idle。两种回退都保证 pet 有画面在动；极端情况（idle 也被拒）
        保留最后渲染帧并释放点击/交互 hold，交给重试路径在 reader 可回收后
        恢复播放——绝不允许无声无息地停在停滞态。
        """
        logging.warning('动画启动被拒绝，回退可播放动画并安排重试: %s', requested)
        restored = False
        registered_prev = False
        if prev_movie is not None:
            # 共享解码：回退上一动画并（重新）起播。若上一素材可共享且其 clip
            # 当前未在播（自然播完/被停后重播 = 新一轮），start() 会拉起新 reader
            # → start() 前注册发布/订阅；仍在播则 start() 为 no-op
            # （其会话已在 _switch 顶部按自然/中止收尾），不必重复注册。
            # 在播判定走公开活动快照（无该面的替身按未在播处理，与改造前的
            # getattr 缺省一致）。
            activity = clip_protocol.clip_activity(prev_movie)
            playing = bool(activity is not None and activity.playing)
            if self._broker_shareable(prev_anim) and not playing:
                self._broker_register(prev_anim, prev_movie)
                registered_prev = True
            restored = prev_movie.start() is not False
            if not restored and registered_prev:
                # 重播也被拒（病态退役池）：撤销刚注册的会话，交给 idle 回退
                self._broker_unregister(prev_anim, prev_movie, natural=False)
        if restored:
            self.anim = prev_anim
            self._click_hold = prev_click_hold
            self._collision_local_bounds = prev_bounds
            # 上一动画已被重播：播完时须再次走 _on_anim_ended 推进动画链
            self._ended_fired = False
            self.movie = prev_movie
            self._rebuild_frame()
            self._update_interaction_hold()
        else:
            self._fallback_playable_idle(requested)
        self._schedule_switch_retry(requested, is_link=is_link)

    def _fallback_playable_idle(self, requested: str) -> None:
        """回退到可播放 idle（不同 clip 实例，通常不受同一退役池影响）。

        idle 也拒绝启动（极端：其自身退役池同样卡死）时，保留最后渲染帧并
        释放点击/交互 hold，交给重试路径在 reader 可回收后恢复播放。
        """
        if not self.idles:
            self._click_hold = False
            self._update_interaction_hold()
            return
        idle_name = self._pick(self.idles, exclude=requested)
        movie = self.lib.movie(idle_name)
        self._connect_movie(idle_name, movie)
        self.anim = idle_name
        self._click_hold = idle_name in self.clicks  # idle 不在 clicks → 释放
        self._collision_local_bounds = None
        self._ended_fired = False
        self.movie = movie
        # 批11：idle 回退同样按当前门控对齐解码节流（见 _switch 同名调用）。
        self._sync_movie_throttle(self._idle_reduction_active())
        movie.stop()
        # 同 _switch：idle 回退也必须从头播，清圈末软停驻留（公开控制口）。
        self._clear_park(movie)
        movie.jumpToFrame(0)
        movie.set_playback_speed(self.playback_speed)  # 核心成员，口径同 _switch
        self._push_recycle(movie)  # 批11-B1：同 _switch 推送回收阈值到回退 idle clip
        self._rebuild_frame()
        # 共享解码：回退到可共享 idle 起播前注册（hub 按源存活分流）。
        self._broker_register(idle_name, movie)
        if movie.start() is False:
            # 极端：idle 也被拒——保留最后渲染帧，释放 hold，等重试恢复
            logging.warning('idle 回退也被拒绝（其退役池卡死）: %s', idle_name)
            self._broker_unregister(idle_name, movie, natural=False)
            self._click_hold = False
            self._update_interaction_hold()
            return
        self._update_interaction_hold()

    def _schedule_switch_retry(self, requested: str, is_link: bool = False) -> None:
        """安排稍后重试被拒绝的动画（有次数上限，病态 reader 永不退出时放弃）。

        is_link 标记请求来源（Agent 联动）：联动重试随 Agent 回到 idle /
        新联动请求取消（B7 复审 R2）。
        """
        self._pending_switch = requested
        self._pending_switch_link = is_link
        if self._switch_retry_count >= _SWITCH_RETRY_MAX:
            logging.warning('动画启动重试已达上限，放弃稍后重试: %s', requested)
            self._pending_switch = None
            self._pending_switch_link = False
            self._switch_retry_count = 0
            return
        self._switch_retry_count += 1
        self._switch_retry_timer.start()

    def _cancel_pending_switch_retry(self) -> None:
        """取消待重试动画（B7 复审 R2）：停表并清空待重试状态。

        用于：窗口隐藏（pause_activity）、Agent 回到 idle（联动来源）、
        新联动请求覆盖旧联动重试。
        """
        self._switch_retry_timer.stop()
        self._pending_switch = None
        self._pending_switch_link = False
        self._switch_retry_count = 0

    def _on_switch_retry_timeout(self) -> None:
        """重试被拒绝的动画；窗口已隐藏/关闭则不重试。"""
        requested = self._pending_switch
        is_link = self._pending_switch_link
        self._pending_switch = None
        self._pending_switch_link = False
        self._switch_retry_timer.stop()  # 本次重试已执行，单次计时器任务结束
        if requested is None:
            return
        if self._hidden_paused or getattr(self, '_closing', False):
            self._switch_retry_count = 0
            return
        self._switch(requested, _link_request=is_link)

    def _restart_current_clip(self, name: str) -> bool:
        """当前 clip 原地续播的唯一出口：清驻留态 + 回首帧 + 复位末帧标志 + 起播。

        拖拽续播 / 弹射飞行续播 / 多圈移动中间圈续圈三处共用。此前各处各抄一份，
        P0-1 正是「三份拷贝漏了一份」：漏复位 `_ended_fired` 会让续圈后的末帧收口
        被永久挡住。返回 False = `start()` 被拒，调用方按各自场景降级。
        """
        movie = self.movie
        self._clear_park(movie)     # 清圈末驻留，保证 start() 走 fresh start
        self._push_recycle(movie)   # 批11-B1 P2-2：不经 _switch 的重启要补推回收阈值
        movie.jumpToFrame(0)
        self._ended_fired = False   # 末帧收口已置位；不复位则下一圈末帧被挡住
        if movie.start() is False:
            return False
        if self._pending_switch == name:  # 只清「正是本动画」的待重试（B7 R2）
            self._pending_switch = None
            self._pending_switch_link = False
            self._switch_retry_count = 0
            self._switch_retry_timer.stop()
        return True

    def _on_clip_finished(self, name: str) -> None:
        """WebMClip 播完兜底：正常路径在末尾帧处由 _on_frame 提前 stop，
        这里只处理“末尾帧被丢弃、结束标记被消费”的异常路径，推进动画链。"""
        if self._hidden_paused or getattr(self, '_closing', False):
            return
        if name != self.anim or self.movie is None:
            # 批12 复审 N1：弃播 clip（mid-play 切走/有限流 EOF）结束时残余帧流
            # 会重填已清的显示槽——在结束标记消费点补清（FIFO 保证其后无新帧）。
            old = self.lib.movies().get(name)
            self._clear_display_slot(old)
            return
        if not self._ended_fired:
            self._ended_fired = True
            self._on_anim_ended(name)
