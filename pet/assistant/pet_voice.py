# -*- coding: utf-8 -*-
"""桌宠代言（4.5.0 收口）：一轮活儿落定时，让**桌宠本人**说一句短话。

这是"桌宠内嵌的助手"和"又一个聊天窗口"最直观的差别：面板收起来了，活干完了，
结果不该只躺在右下角一条通知里——桌宠头上冒一句短话（「弄好了」+ 一颗「点我看」
按钮），点一下就回到那一轮。要用户点头的时候同理：「有一步要你点头」。

短话**不分场景**（第二轮复审 P1-6）：这一句要能套在查天气、陪聊、定提醒、整理文件
任何一轮成功收尾上，所以句子里不许出现"这一轮干的是哪一类活"（「整理好了」就是这么
出戏的），也不许换成「完成 / 成功」这种系统口吻或拿语气词充可爱。四条交付短话的
真源在 ``notify``（`SHORT_DONE` / `SHORT_FAILED` / `SHORT_STOPPED` / `SHORT_ENDED`），
这里只转出。

三条纪律，一条都不许松：

* **判据不新造**。交付那句泡的发生点就是面板判 ``notify.should_notify`` 为真、
  调 ``notifier`` 的那一刻（泡与系统通知同生同灭，不多一次判断）；待批那句走
  **同一个** ``should_notify``，事实取自面板自己那两个读取面
  （``_notifications_enabled`` / ``_quiet_now``，后者就是
  ``window_alerts.quiet_suppressed`` 的口径）。
* **拓扑无关**。legacy 走 ``PetWindow.show_bubble``；overlay 走**该 slot 那只
  sprite** 的呈现器（``OverlayShell.sprite_presenter``）。本模块只负责"找到这一轮
  发起的那只宠的气泡面"，不新造呈现面，也不碰任何骨架文件的预算。
* **别人的气泡绝不误收**。气泡是共享的呈现面（提醒队列、歌词、自言自语都会用），
  所以自动收起前必须核对"现在挂着的就是我那句"——核对不上就一句话都不动。核对要连
  **是哪一句**一起核（每次 `say` 带序号）：同文案连着说两句时，光比文案一定会误收。

``request_link_anim``（桌宠动作）**本次刻意不用**：overlay 的子宠没有等价链
（``_SpriteServicePresenter.request_link_anim`` 只对主 sprite 生效），用它就会
变成"子肥鱼把活干完了，主肥鱼跳一下"，比不播更不像话。

**覆盖面（第二轮复审 P2-4 后如实收窄）**：今天只有**写授权**那一句——写确认卡是拿
面板当 Qt 父对象建的，`QEvent.ChildAdded` 才看得见它。**执行授权**那张卡在结构上
进不了这条缝：`QtConfirmBroker` 唯一的"卡已展示"信号是 `ask(..., on_shown=)` 这个
**每请求传入**的回调（没有订阅面、也没有谁能挂上去），而生产装配
``exec_runtime._default_broker`` 只给 `surface_provider`、不给 `parent_provider`
⇒ 卡片是独立顶层窗，面板收不到任何 ChildAdded。改它要动
``pet/chat/exec_runtime.py``（本工单范围外，且执行确认面只许收紧或等价）。这一条
记在 `docs/BACKLOG.md`，口径钉子是
``tests/test_assistant_pet_voice.py::test_the_exec_approval_card_has_no_seam_into_the_pet``。
"""

from __future__ import annotations

import logging
import weakref

import shiboken6
from PySide6.QtCore import QEvent, QObject, QTimer

from . import notify as notify_mod

log = logging.getLogger(__name__)

#: 交给用户点的那颗按钮（气泡内交互按钮；点击 = 回到那一轮）。句子那边不再重复
#: 这一句：短话只说"这一轮怎么了"，"点我"这件事由按钮自己说。
CLICK_LABEL = "点我看"

#: 交付气泡在屏上的时长（气泡自带的那一行字，不是通知卡的寿命）。
DELIVERY_MS = 6000
#: 待批气泡挂多久（审批卡自己有 120 秒上限，这里只负责别让泡永远挂着）。
APPROVAL_MS = 20000

#: 待批那句短话（比交付那句更"要你动手"，所以是祈使句）。
APPROVAL_TEXT = "有一步要你点头"

#: 同名同义：交付短话的真源在 `notify`（同一份正文短说），这里只做转出。
SHORT_DONE = notify_mod.SHORT_DONE
SHORT_FAILED = notify_mod.SHORT_FAILED
SHORT_STOPPED = notify_mod.SHORT_STOPPED
SHORT_ENDED = notify_mod.SHORT_ENDED


# ---------------------------------------------------------------- 找那只宠


def _overlay_shell(instance):
    """这个实例所在进程的 overlay 壳（legacy 拓扑没有 → None）。"""
    shell = getattr(instance, "shell", None)
    return getattr(shell, "_overlay_shell", None)


def _sprite_host(overlay, slot):
    """该 slot 的 sprite 呈现器（带 ``presentation_available``：宠没了就不呈现）。"""
    sprite_for_slot = getattr(overlay, "_sprite_for_slot", None)
    if not callable(sprite_for_slot):
        return None
    sprite = sprite_for_slot(slot)
    if sprite is None:
        return None   # 这只宠不在（关掉了）：不许落到别宠头上
    presenter = getattr(overlay, "sprite_presenter", None)
    if callable(presenter):
        host = presenter(sprite)
        if host is not None:
            return host
    fallback = getattr(overlay, "_sprite_host", None)
    return fallback(sprite) if callable(fallback) else None


def pet_host(instance):
    """**这一轮发起的那只宠**的气泡面（拿不到就 None，调用方一句都不说）。"""
    window = getattr(instance, "win", None)
    if window is not None and callable(getattr(window, "show_bubble", None)):
        return window                                   # legacy：PetWindow 本人
    overlay = _overlay_shell(instance)
    if overlay is None:
        return None
    return _sprite_host(overlay, getattr(instance, "slot_id", None))


def _bubble_of(host):
    """宿主当前那只气泡控件（两个拓扑在这里才分叉，别处不必知道）。"""
    bubble = getattr(host, "_speech_bubble", None)      # legacy：PetWindow 自己那只
    if bubble is not None:
        return bubble
    shell = getattr(host, "_shell", None)               # overlay：按 sprite 取跟随器
    follower_for = getattr(shell, "_bubble_for", None)
    if callable(follower_for):
        return getattr(follower_for(getattr(host, "_sprite", None)), "bubble", None)
    return None


def _host_alive(host) -> bool:
    """这个宿主还是**活的**吗：Qt 对象问 C++ 那边，非 Qt 替身一律算活。

    为什么非问不可：窗口走 `deleteLater()` 之后 Python wrapper 还活着
    （`instance.win` 仍指着它，Python 方法照样 `getattr` 得到），只有
    `shiboken6.isValid` 说得出"已经销毁"。不问就会往一只没了的气泡面上冒泡——上屏
    "成功"、用户什么也看不到，这正是"桌宠不说话"最像 bug 的形态。
    """
    if not isinstance(host, QObject):
        return True
    try:
        return bool(shiboken6.isValid(host))
    except Exception:  # noqa: BLE001 - 判不了就按活处理（绝不因此永久静音）
        log.debug("判断桌宠宿主存活失败（按活着处理）", exc_info=True)
        return True


# ---------------------------------------------------------------- 代言


class PetVoice:
    """一个实例的"桌宠之口"：说什么、冒在谁头上、点一下回到哪儿。"""

    def __init__(self, instance) -> None:
        self._instance = instance
        #: 上一次**真的上屏**的那一句的序号。收起/点击前核对它（见 `_dismiss_scheduled`）。
        self._seq = 0

    def host(self):
        """**现在**这只宠的气泡面（每次都现取，不缓存）。

        宿主会换（切角色 / 窗体重建 / 那只宠关掉再打开），缓存一份就等于把之后所有
        的话都说给一只已经不在的宠听；而取用失败又被就地吃掉，表现出来只是"桌宠不
        说话"——比冒在别宠头上更难查。所以这里不缓存，并顺手核对它还是活的 Qt 对象。
        """
        try:
            host = pet_host(self._instance)
        except Exception:  # noqa: BLE001 - 宿主可能已随那只宠销毁
            log.debug("取桌宠宿主失败（这一句不说）", exc_info=True)
            return None
        return host if host is not None and _host_alive(host) else None

    def say(self, text: str, on_click=None, *, duration_ms: int = DELIVERY_MS) -> bool:
        """让这只宠冒一句 ``text``；``on_click`` 给定时并在气泡里放一颗按钮。

        返回是否真的上了屏（宿主不在 / 正在飞 / 被抑制期挡住都是 False——那时
        调用方什么都不用补做，气泡是**旁路**，不是交付本身）。
        """
        host = self.host()
        show = getattr(host, "show_bubble", None)
        if not callable(show):
            return False
        line = str(text or "").strip()
        if not line:
            return False
        seq = self._seq + 1                     # 上了屏才算数（见下面那行赋值）
        buttons = None
        if callable(on_click):
            buttons = [(CLICK_LABEL, self._click_binding(seq, line, on_click))]
        try:
            shown = show(line, duration_ms=int(duration_ms), buttons=buttons)
        except TypeError:
            # 替身/旧宿主没有 buttons 形参：退化成纯气泡（宁可点不到，也不冒异常）。
            shown = show(line, duration_ms=int(duration_ms))
        except Exception:  # noqa: BLE001 - 气泡是旁路：坏了不许影响交付结果
            log.exception("桌宠气泡上屏失败（已忽略）")
            return False
        if not shown:
            return False
        self._seq = seq
        self._schedule_dismiss(seq, line, max(1000, int(duration_ms)))
        return True

    def _click_binding(self, seq: int, line: str, on_click):
        """按钮回调：先办正事（回跳），再把**它自己**那一条泡收起来。"""

        def _clicked() -> None:
            try:
                on_click()
            except Exception:  # noqa: BLE001 - 点击不许把界面炸掉
                log.exception("点桌宠气泡后的回跳失败（已忽略）")
            finally:
                self._dismiss_scheduled(seq, line)

        return _clicked

    def _schedule_dismiss(self, seq: int, line: str, delay_ms: int) -> None:
        """到点自动收起——否则交互气泡（带按钮 = sticky）会一直挂着。"""
        QTimer.singleShot(delay_ms, lambda: self._dismiss_scheduled(seq, line))

    def _dismiss_scheduled(self, seq: int, line: str) -> bool:
        """定时器/点击要收起时走这里：**先核对序号**，再核对文案。

        同文案连着说两句（两轮都在 6 秒内以「弄好了」收尾）时，第一条的定时器如果
        只核文案就一定收掉第二条——用户看到的是一条刚冒出来就消失的气泡。序号是唯一
        分得清"哪一句"的东西（文案在两句之间是相等的）。
        """
        if seq != self._seq:
            return False
        return self.dismiss(line)

    def dismiss(self, line: str) -> bool:
        """收起**我们自己**那条泡。

        核对不上（现在挂的是别人的提醒/歌词/自言自语）就一句话都不动：气泡是共享
        呈现面，误收一次用户就丢一条提醒。overlay 主宠那条泡的 sticky 账记在**壳**
        上（子宠那条不在），所以收口点必须跟着账走：谁的账谁清，否则气泡被隐藏后
        会被 sticky 恢复逻辑重新挂回来。
        """
        try:
            host = self.host()
            if host is None:
                return False
            shell = getattr(host, "_shell", None)
            for owner in (host, shell):
                sticky = str(getattr(owner, "_sticky_text", "") or "") if owner else ""
                if sticky and sticky != line:
                    return False
            bubble = _bubble_of(host)
            text = str(getattr(bubble, "_raw_text", "") or "") if bubble else ""
            if text and text != line:
                return False
            target = host
            if shell is not None and str(
                    getattr(shell, "_sticky_text", "") or "") == line:
                target = shell
            hider = getattr(target, "hide_bubble", None)
            if not callable(hider):
                return False
            hider()
            return True
        except Exception:  # noqa: BLE001 - 宿主可能已随那只宠销毁
            log.debug("收起桌宠气泡失败（已忽略）", exc_info=True)
            return False

    def say_delivery(self, body: str, on_click=None) -> bool:
        """这一轮落定了：说一句与通知正文同口径的短话。"""
        return self.say(notify_mod.short_phrase(body), on_click)

    def say_approval(self, on_click=None) -> bool:
        """有人在等你点头：说一句「有一步要你点头」。"""
        return self.say(APPROVAL_TEXT, on_click, duration_ms=APPROVAL_MS)


def voice_for(instance):
    """这个实例的桌宠之口；没有可说话的那只宠就 None（调用方据此不加代言层）。"""
    if instance is None:
        return None
    try:
        host = pet_host(instance)
    except Exception:  # noqa: BLE001 - 取宿主失败 = 没有说话的那只宠
        log.debug("桌宠代言取宿主失败（按没有说话的那只处理）", exc_info=True)
        return None
    return PetVoice(instance) if host is not None else None


class DeliveryNotifier:
    """``AppShell.system_notify`` 的**同一份出口** + 桌宠那一句（不是第二套通知）。

    面板只在 ``notify.should_notify`` 为真时才调它一次，所以这里既不重新判一次
    "该不该打扰"，也不可能越过那道闸门——泡与通知同生同灭。
    """

    def __init__(self, delegate, voice) -> None:
        self._delegate = delegate
        self._voice = voice

    def __call__(self, title, message, *, on_click=None, **kwargs):
        result = None
        if callable(self._delegate):
            result = self._delegate(title, message, on_click=on_click, **kwargs)
        try:
            self._voice.say_delivery(message, on_click)
        except Exception:  # noqa: BLE001 - 代言是旁路：坏了不许挡住通知
            log.exception("桌宠代言发话失败（已忽略）")
        return result


# ---------------------------------------------------------------- 待批那一句


def _confirm_card_types() -> tuple:
    """算作"要你点头"的那几种**页内**确认面。类名就是判据，改名会**响亮**红。

    **今天只有写授权**（`write_confirm.WriteConfirmStrip`：会话区里的一条页内确认条）。
    执行授权那个面结构上不在这一缝里（第二轮复审 P2-4，选 (b)）：`QtConfirmBroker` 只有
    `ask(..., on_shown=)` 这个**每请求传入**的回调，没有订阅面；而生产装配
    `exec_runtime._default_broker` 只给 `surface_provider`、不给 `parent_provider` ⇒ 那个
    面是独立顶层窗，面板收不到 `ChildAdded`。改它要动
    `pet/chat/exec_runtime.py`（本工单范围外，且执行确认面只许收紧或等价），已登记
    在 `docs/BACKLOG.md`；口径钉子是
    `tests/test_assistant_pet_voice.py::test_the_exec_approval_card_has_no_seam_into_the_pet`。
    """
    from .write_confirm import WriteConfirmStrip

    return (WriteConfirmStrip,)


class ApprovalWatch(QObject):
    """盯住"又冒出一条待批确认面"这件事的唯一事件缝。

    确认面是以**页内控件**的形态建出来的：写确认条长在面板会话区里
    （`write_confirm.mount` 把它设成 `conversation_body` 的子对象），而
    ``QEvent.ChildAdded`` / ``ChildPolished`` **只发给新子对象的父对象**——所以过滤器要
    装在**那个父对象**上，而不是只装在面板上（`watch_host`：面板在装上守卫时一次、
    会话区在第一次摆条时补一次，两次都幂等）。这样既不用在面板里加信号，也不轮询。
    """

    #: 已说过话的卡（弱引用判据 + 有界：一张卡最多冒一句，不随回合数增长）。
    SEEN_LIMIT = 16

    def __init__(self, panel, voice, on_click=None) -> None:
        super().__init__(panel)
        self._panel = panel
        self._voice = voice
        self._on_click = on_click
        #: 装了过滤器的宿主（面板 + 会话区；叶内面长在谁身上就要装到谁身上）。
        self._hosts: list = []
        # **弱引用集合**：判据是对象身份，不是 `id()`。`id()` 在卡被回收之后会复用到
        # 下一张卡上，那张新卡就会被静默跳过（用户等不到那句「有一步要你点头」，而
        # 卡本身照常摆出来）。弱引用还顺手把"卡没了"变成"记录自己消失"，长会话里
        # 不会无界增长；`SEEN_LIMIT` 只兜住"卡一直不销毁"的极端情况。
        self._seen: "weakref.WeakSet" = weakref.WeakSet()
        self._closed = False

    def watch_host(self, host) -> None:
        """在另一个宿主上也装同一只过滤器（幂等）：页内确认面长在会话区里。

        `ChildAdded` 只发给父对象，所以只装在面板上会漏掉挂在会话区里的那一条——
        用户等不到"有一步要你点头"那句，而且不会有任何报错。
        """
        if self._closed or not isinstance(host, QObject):
            return
        if any(item is host for item in self._hosts):
            return
        self._hosts.append(host)
        host.installEventFilter(self)

    def stop(self) -> None:
        """面板收口时摘掉自己（幂等）。"""
        if self._closed:
            return
        self._closed = True
        for host in self._hosts:
            try:
                host.removeEventFilter(self)
            except Exception:  # noqa: BLE001 - 宿主可能已经销毁
                log.debug("摘掉待批守卫失败（宿主已销毁）", exc_info=True)
        self._hosts = []

    # ---- Qt 事件缝 ------------------------------------------------------

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 (Qt 命名)
        if self._closed:
            return False
        if event.type() in (QEvent.Type.ChildAdded, QEvent.Type.ChildPolished):
            try:
                self._on_child(event.child())
            except Exception:  # noqa: BLE001 - 守卫坏了不许影响确认卡本身
                log.exception("待批守卫处理子对象失败（已忽略）")
        return False

    def _on_child(self, child) -> None:
        if not isinstance(child, _confirm_card_types()):
            return
        if not self._claim(child):
            return
        if not self._should_speak():
            return
        if self._voice is None:
            return
        self._voice.say_approval(self._on_click)

    def _claim(self, child) -> bool:
        """这张卡是不是**第一次**见到——按对象身份判，同一次展示只冒一句。

        同一张卡会来两次（`ChildAdded` 之后还有 `ChildPolished`），所以要记；但记住的
        必须是**那个对象**：只记 `id()` 那个整数，等它被回收、整数复用到新卡上时，新卡
        就被当成"已经说过"而静默跳过。
        """
        if child in self._seen:
            return False
        self._seen.add(child)
        while len(self._seen) > self.SEEN_LIMIT:
            self._seen.pop()   # MutableSet 的 mixin：卡一直不销毁时随便丢一条，形状不变
        return True

    def _should_speak(self) -> bool:
        """判据只有 ``notify.should_notify`` 一处（与后台交付通知同一份口径）。"""
        panel = self._panel
        return bool(notify_mod.should_notify(
            delivered=True,
            hidden=bool(panel.isHidden()),
            minimized=bool(panel.isMinimized()),
            enabled=_panel_flag(panel, "_notifications_enabled", default=False),
            quiet=_panel_flag(panel, "_quiet_now", default=True)))


def _panel_flag(panel, name: str, *, default: bool) -> bool:
    """读面板自己那个**既有**判断面；读不到按 ``default``（不打扰那一边）。"""
    reader = getattr(panel, name, None)
    if not callable(reader):
        return default
    try:
        return bool(reader())
    except Exception:  # noqa: BLE001 - 状态不可知就不打扰
        log.debug("读取面板打扰状态失败（按不打扰处理） name=%s", name, exc_info=True)
        return default


def watch_approvals(panel, voice, on_click=None):
    """在面板上装一只待批守卫（幂等：已有就复用，不再装第二只）。"""
    if panel is None or voice is None or not isinstance(panel, QObject):
        # 没有 Qt 面板（替身/独立进程）就没有这条事件缝：少那一句，别的不受影响。
        return None
    existing = getattr(panel, "_pet_voice_watch", None)
    if existing is not None:
        return existing
    try:
        watcher = ApprovalWatch(panel, voice, on_click)
        watcher.watch_host(panel)
        panel._pet_voice_watch = watcher
        panel.destroyed.connect(lambda *_a, watcher=watcher: watcher.stop())
    except Exception:  # noqa: BLE001 - 挂不上就只少了待批那句，交付照旧
        log.debug("待批守卫挂载失败（已忽略）", exc_info=True)
        return None
    return watcher


__all__ = [
    "APPROVAL_MS", "APPROVAL_TEXT", "ApprovalWatch", "CLICK_LABEL",
    "DELIVERY_MS", "DeliveryNotifier", "PetVoice", "SHORT_DONE", "SHORT_ENDED",
    "SHORT_FAILED", "SHORT_STOPPED", "pet_host", "voice_for", "watch_approvals",
]
