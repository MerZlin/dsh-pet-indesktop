# -*- coding: utf-8 -*-
"""4.5.0 收口：让**桌宠本人**参与交付（助手把活干完/等你点头时冒一句短话）。

用户可见的三件事，本文件逐条钉住：

1. **面板不在眼前才说话**：一轮活干完且面板隐藏/最小化 → 桌宠头上冒一句短话，
   点那颗按钮回到这一轮所在的会话；面板就在眼前时不冒（用户当场看得见）。
   免打扰 / 关掉系统通知时不冒——判据仍只有一处 `notify.should_notify`。
2. **要你点头时也说话**：写授权确认卡被问出来的那一刻（面板这时多半是收起来的）
   冒「有一步要你点头」。
3. **各说各的**：多宠时哪一只发起的这一轮就由哪一只说；那只已经不在就一句都不说
   （宁可漏一条，也不要冒在别宠头上）。

前 9 条用假宿主（`_PetHost`）驱动**真面板 + 真 entry 注入**；`_PetShell` 覆盖
overlay 拓扑的取法（该 slot 的 sprite 呈现器）。气泡找的是**既有接缝**
（`show_bubble`），动作找的是既有入口，本文件不新造任何呈现面。

§5 是第二轮独立复审的返工守卫：宿主重建后不许静音（P2-14）、同文案连着说两句时
第一条的定时器不许收掉第二条（P2-6）、去重不许按 `id()`（P2-5）、执行授权卡结构上
进不了这条缝（P2-4，选 (b) 的口径钉子）、以及面板/窗口销毁之后一个字都不许再碰
（Qt 生命周期）。
"""

from __future__ import annotations

import functools
import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from pet.assistant import entry as asst_entry  # noqa: E402
from pet.assistant import notify as notify_mod  # noqa: E402
from pet.assistant import pet_voice as voice_mod  # noqa: E402
from pet.assistant import write_confirm as write_confirm_mod  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_delivery_notify import (  # noqa: E402
    CODES,
    OUTCOMES,
    _Shell,
    _finish,
    _send,
)
from tests.test_assistant_panel import _FakeService, _panel, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])


def _pump_until(predicate, budget: float = 20.0) -> bool:
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


class _BubbleStub:
    """真气泡在测试里的最小替身：只记"上面是哪一句话"。"""

    def __init__(self) -> None:
        self._raw_text = ""
        self.dismissed = 0

    def dismiss(self) -> None:
        self.dismissed += 1
        self._raw_text = ""


class _PetHost:
    """桌宠宿主替身（legacy `PetWindow` 的形状：`show_bubble` + `hide_bubble`）。"""

    def __init__(self) -> None:
        self.bubbles: list[dict] = []
        self.hidden = 0
        self._speech_bubble = _BubbleStub()
        self._sticky_text = ""
        self._alert_current = None

    def show_bubble(self, text, duration_ms=3200, *, buttons=None, **_kwargs) -> bool:
        self.bubbles.append({
            "text": str(text),
            "duration_ms": int(duration_ms),
            "buttons": list(buttons or []),
        })
        self._speech_bubble._raw_text = str(text)
        if buttons:
            self._sticky_text = str(text)
        return True

    def hide_bubble(self) -> None:
        self.hidden += 1
        self._sticky_text = ""
        self._speech_bubble.dismiss()

    def last_text(self) -> str:
        return self.bubbles[-1]["text"] if self.bubbles else ""


class _SpriteOverlay:
    """overlay 壳的最小替身：`_sprite_for_slot` + `sprite_presenter`。"""

    def __init__(self, sprites: dict) -> None:
        self._sprites = dict(sprites)
        self.presented: list = []

    def _sprite_for_slot(self, slot):
        return self._sprites.get(slot)

    def sprite_presenter(self, sprite=None):
        self.presented.append(sprite)
        return self._sprites.get(("host", sprite))


class _PetShell(_Shell):
    """`AppShell` 替身：多一个 overlay 壳（legacy 侧 `win` 仍是 None）。"""

    def __init__(self, overlay=None) -> None:
        super().__init__()
        self._overlay_shell = overlay


class _PetInstance:
    """`PetInstance` 替身：`entry` 真正用到的那几面（含 `_chat_host`）。"""

    def __init__(self, cfg, shell=None, host=None, slot_id: int = 0) -> None:
        self.config = cfg
        self.shell = shell
        self.slot_id = slot_id
        self.win = host
        self.enable_chat = True
        self.assistant_panel = None
        self.presented: list = []

    def _chat_host(self):
        return self.win

    def _chat_window_usable(self, window):
        import shiboken6

        return window is not None and shiboken6.isValid(window)

    def _present_dialog(self, window, before_present=None, attempt=0):
        self.presented.append(window)
        if window.isMinimized():
            window.showNormal()
        else:
            window.show()
        window.raise_()


def _arm(tmp_path, *, instance=None):
    """装实例 + 面板：通知/代言/回跳全走 `entry` 自己那两个对象。"""
    cfg = Config(base=tmp_path)
    if instance is None:
        instance = _PetInstance(cfg, _PetShell(), _PetHost())
    else:
        instance.config = cfg
    service = _FakeService()
    from pet.assistant.panel import AssistantPanel

    window = AssistantPanel(
        cfg,
        service=service,
        pet_window=instance._chat_host(),
        notifier=asst_entry.notifier_for(instance),
        reveal_session=functools.partial(asst_entry.reveal_session, instance),
    )
    instance.assistant_panel = window
    # 真装配再走一遍：看待批的那只守卫就是在 `open_panel` 里装上的（面板已在位时
    # 只做「找到现有窗口 + 呈现」，不重建）。
    asst_entry.open_panel(instance)
    assert instance.assistant_panel is window
    return window, service, cfg, instance


def _calls(instance) -> list:
    return instance.shell.notices.calls


# ============================================================ 1. 判据与短话（零窗口）


def test_the_short_line_never_claims_a_success_the_body_does_not():
    """短话只能重复正文已经说过的事：失败/停下绝不说那句"做完了"的短说法。"""
    for outcome in OUTCOMES:
        for code in CODES:
            body = notify_mod.build_notice(outcome=outcome, code=code).body
            short = notify_mod.short_phrase(body)
            assert short and len(short) <= 20, short
            if "做完了" not in body:
                assert short != voice_mod.SHORT_DONE, (outcome, code, body, short)
            if "没做成" in body:
                assert short != voice_mod.SHORT_DONE, short
            assert "点一下" not in short, "短话里不该再抄通知的整句尾巴"


def test_the_short_line_for_a_normal_finish_is_the_designed_one():
    body = notify_mod.build_notice(outcome="completed").body
    assert notify_mod.short_phrase(body) == voice_mod.SHORT_DONE


#: 桌宠短话里不许出现的**任务专名**：说出这一轮干的是哪一类活，就等于把桌宠变成任务
#: 播报器（复审第二轮 P1-6 的原形：「整理好了」被原样搬到查天气 / 陪聊的轮次上）。
_SCENE_WORDS = ("整理", "收拾", "文件", "文件夹", "下载", "桌面", "截图", "资料",
                "文档", "命令", "代码", "脚本")
#: 系统口吻（「完成」「成功」）与语气词（靠「啦」「哦」充可爱）两头都不许借。
_SYSTEM_WORDS = ("完成", "成功", "失败", "任务", "进程")
_FILLER_WORDS = ("啦", "呀", "哦", "哈", "嘛", "呗", "哎")


def test_every_line_the_pet_says_is_scene_neutral():
    """桌宠的每一句只描述"这一轮怎么了"，不带这一轮干的**是哪一类活**。

    为什么钉在常量上：这条性质（同一句话套到查天气、陪聊、定提醒、整理文件上都读得
    通）是文案本身的性质，跑不出第二个真源；短话是**桌宠本人**在说话，不是系统提示。
    """
    lines = {
        "SHORT_DONE": voice_mod.SHORT_DONE,
        "SHORT_FAILED": voice_mod.SHORT_FAILED,
        "SHORT_STOPPED": voice_mod.SHORT_STOPPED,
        "SHORT_ENDED": voice_mod.SHORT_ENDED,
        "APPROVAL_TEXT": voice_mod.APPROVAL_TEXT,
    }
    for name, line in lines.items():
        assert line and len(line) <= 12, (name, line)
        for word in _SCENE_WORDS + _SYSTEM_WORDS + _FILLER_WORDS:
            assert word not in line, f"{name} 出戏 / 系统口吻 / 语气词：{word!r} in {line!r}"
        assert voice_mod.CLICK_LABEL not in line, (
            f"{name} 把按钮那句话又说了一遍：{line!r}")


def _hidden_round(tmp_path, text: str) -> str:
    """跑一轮真的交付：面板藏起来 → 用户说一句 → 收到终态。返回桌宠说的那句。"""
    host = _PetHost()
    window, service, cfg, instance = _arm(
        tmp_path, instance=_PetInstance(None, _PetShell(), host))
    try:
        window.show()
        window.hide()
        rid = _send(window, service, text)
        _finish(window, service, rid)
        assert len(host.bubbles) == 1, host.bubbles
        return host.last_text()
    finally:
        window._release()
        _pump_deferred()


def test_a_chat_round_and_a_file_round_end_with_the_same_line(tmp_path):
    """陪聊与整理文件**说同一句话**：桌宠的短话不跟着这一轮的内容走。"""
    chat = _hidden_round(tmp_path / "chat", "陪我聊两句吧，今天有点累")
    files = _hidden_round(tmp_path / "files", "把下载文件夹里的截图整理一下")
    assert chat == files == voice_mod.SHORT_DONE, (chat, files)
    for line in (chat, files):
        for word in _SCENE_WORDS:
            assert word not in line, f"这一句带上了那一类活的影子：{word!r} in {line!r}"
        assert "点一下" not in line, "短话里不该再抄通知的整句尾巴"


# ============================================================ 2. 交付那一句


def test_a_hidden_panel_makes_the_pet_say_one_short_line(tmp_path):
    """面板隐藏 + 这一轮落盘确认 → 桌宠冒一句，通知照旧发一条。"""
    host = _PetHost()
    window, service, cfg, instance = _arm(
        tmp_path, instance=_PetInstance(None, _PetShell(), host))
    try:
        window.show()
        window.hide()
        rid = _send(window, service, "整理一下桌面")
        _finish(window, service, rid)

        assert len(host.bubbles) == 1, host.bubbles
        assert host.last_text() == voice_mod.SHORT_DONE
        (button,) = host.bubbles[0]["buttons"]
        assert button[0] == voice_mod.CLICK_LABEL
        assert len(_calls(instance)) == 1, "系统通知照旧发（气泡只是多一只手）"
    finally:
        window._release()
        _pump_deferred()


def test_a_visible_panel_keeps_the_pet_quiet(tmp_path):
    """面板就在眼前：既不弹通知，也不让桌宠说话。"""
    host = _PetHost()
    window, service, cfg, instance = _arm(
        tmp_path, instance=_PetInstance(None, _PetShell(), host))
    try:
        window.show()
        assert not window.isHidden()
        rid = _send(window, service, "做件事")
        _finish(window, service, rid)
        assert host.bubbles == [], host.bubbles
        assert _calls(instance) == []
    finally:
        window._release()
        _pump_deferred()


@pytest.mark.parametrize("blocked", ["quiet", "off"])
def test_quiet_or_switched_off_notifications_keep_the_pet_quiet(tmp_path, blocked):
    """免打扰 / 关掉系统通知：一个字节都不冒（判据仍只有 `should_notify` 一处）。"""
    host = _PetHost()
    window, service, cfg, instance = _arm(
        tmp_path, instance=_PetInstance(None, _PetShell(), host))
    try:
        if blocked == "quiet":
            window._quiet_now = lambda: True
        else:
            window._notifications_enabled = lambda: False
        window.show()
        window.hide()
        rid = _send(window, service, "做件事")
        _finish(window, service, rid)
        assert host.bubbles == [], host.bubbles
        assert _calls(instance) == []
    finally:
        window._release()
        _pump_deferred()


def test_an_unconfirmed_write_keeps_the_pet_silent(tmp_path):
    """写盘没确认就冒那句「弄好了」= 说谎。气泡跟着 `should_notify` 一起闭嘴。"""
    from tests.test_assistant_delivery_notify import _StoreProbe

    host = _PetHost()
    window, service, cfg, instance = _arm(
        tmp_path, instance=_PetInstance(None, _PetShell(), host))
    try:
        window.show()
        window.hide()
        rid = _send(window, service, "做件事")
        window.store = _StoreProbe(window.store, pending=True, flushed=True)
        service.finished.emit(rid, "答案")
        app.processEvents()
        turn_id = next(iter(window._delivery_barriers))
        window._delivery_barriers[turn_id]["attempts"] = 1000   # 换成"已经等满"
        window._poll_delivery_barrier(turn_id)
        _pump_deferred()

        assert host.bubbles == [], f"写盘没确认，桌宠一个字都不许说：{host.bubbles}"
        assert "保存失败" in window.state_text()
    finally:
        window._release()
        _pump_deferred()


def test_clicking_the_pet_bubble_returns_to_that_turn(tmp_path):
    """点气泡上那颗按钮 = 打开这个实例的面板并切回这一轮的会话，气泡随即收起。"""
    host = _PetHost()
    window, service, cfg, instance = _arm(
        tmp_path, instance=_PetInstance(None, _PetShell(), host))
    try:
        from tests.test_assistant_delivery_notify import _seed_sessions

        window.show()
        window.hide()
        rid = _send(window, service, "干活")
        turn_session = window.current_session_id()
        _finish(window, service, rid)
        (other,) = _seed_sessions(cfg, [("", "上一轮归档")])
        window.show()
        window.select_session(other)
        window.hide()
        instance.presented.clear()

        host.bubbles[-1]["buttons"][0][1]()
        _pump_deferred()

        live = instance.assistant_panel
        assert live is not None and live.isVisible(), "点气泡要把面板带回前台"
        assert live.current_session_id() == turn_session, "回到这一轮所在的会话"
        assert host.hidden >= 1, "点过的那条气泡要收起来（不许一直挂着）"
    finally:
        window._release()
        _pump_deferred()


# ============================================================ 3. 待批那一句


def test_a_pending_write_approval_speaks_on_the_pet(tmp_path):
    """写授权确认卡被问出来的那一刻：面板收起来了 → 桌宠说「有一步要你点头」。"""
    host = _PetHost()
    window, service, cfg, instance = _arm(
        tmp_path, instance=_PetInstance(None, _PetShell(), host))
    try:
        window.show()
        window.hide()
        bridge = window._make_write_bridge()
        pending = write_confirm_mod._Pending(
            token="t1", tool="fs_write", kind="write")
        bridge.asked.emit(pending)
        assert _pump_until(lambda: host.bubbles, 10.0), "待批时桌宠必须开口"
        assert host.last_text() == voice_mod.APPROVAL_TEXT, host.bubbles
        assert bridge.dialog() is not None, "卡本身要真的建出来（气泡只是旁路）"
        (button,) = host.bubbles[0]["buttons"]
        assert button[0] == voice_mod.CLICK_LABEL
        bridge.cancel("test-over")
    finally:
        window._release()
        _pump_deferred()


@pytest.mark.parametrize("blocked", ["quiet", "off"])
def test_quiet_or_switched_off_notifications_also_silence_the_approval_line(
        tmp_path, blocked):
    """待批那句走的是**同一个** `should_notify`：免打扰/关通知时一句都不冒。"""
    host = _PetHost()
    window, service, cfg, instance = _arm(
        tmp_path, instance=_PetInstance(None, _PetShell(), host))
    try:
        if blocked == "quiet":
            window._quiet_now = lambda: True
        else:
            window._notifications_enabled = lambda: False
        window.show()
        window.hide()
        bridge = window._make_write_bridge()
        bridge.asked.emit(write_confirm_mod._Pending(
            token="t3", tool="fs_write", kind="write"))
        assert _pump_until(lambda: bridge.dialog() is not None, 10.0)
        app.processEvents()
        assert host.bubbles == [], host.bubbles
        bridge.cancel("test-over")
    finally:
        window._release()
        _pump_deferred()


def test_clicking_the_approval_bubble_opens_the_panel_and_keeps_the_turn(tmp_path):
    """点「有一步要你点头」：面板回到前台（卡就在它上面），会话不被打断。"""
    host = _PetHost()
    window, service, cfg, instance = _arm(
        tmp_path, instance=_PetInstance(None, _PetShell(), host))
    try:
        window.show()
        rid = _send(window, service, "改个文件")
        session_id = window.current_session_id()
        window.hide()
        bridge = window._make_write_bridge()
        bridge.asked.emit(write_confirm_mod._Pending(
            token="t4", tool="fs_write", kind="write"))
        assert _pump_until(lambda: host.bubbles, 10.0)
        instance.presented.clear()
        host.bubbles[-1]["buttons"][0][1]()
        _pump_deferred()
        assert instance.presented, "点待批气泡要把面板带回前台"
        assert instance.assistant_panel.isVisible()
        assert instance.assistant_panel.current_session_id() == session_id
        bridge.cancel("test-over")
        service.finished.emit(rid, "好了")
        _pump_until(lambda: not window._delivery_barriers, 20.0)
    finally:
        window._release()
        _pump_deferred()


def test_a_visible_panel_does_not_speak_for_a_pending_approval(tmp_path):
    """卡就在眼前（面板可见）：桌宠不插嘴。"""
    host = _PetHost()
    window, service, cfg, instance = _arm(
        tmp_path, instance=_PetInstance(None, _PetShell(), host))
    try:
        window.show()
        bridge = window._make_write_bridge()
        bridge.asked.emit(write_confirm_mod._Pending(
            token="t2", tool="fs_write", kind="write"))
        assert _pump_until(lambda: bridge.dialog() is not None, 10.0)
        app.processEvents()
        assert host.bubbles == [], host.bubbles
        bridge.cancel("test-over")
    finally:
        window._release()
        _pump_deferred()


# ============================================================ 4. 多宠各说各的


def test_each_pet_speaks_only_its_own_turn(tmp_path):
    """多宠：A 那一轮由 A 说，B 那一轮由 B 说；点 A 的泡只回 A 的会话。"""
    host_a, host_b = _PetHost(), _PetHost()
    shell = _PetShell()
    inst_a = _PetInstance(None, shell, host_a)
    inst_b = _PetInstance(None, shell, host_b)
    window_a, service_a, cfg_a, _a = _arm(tmp_path / "a", instance=inst_a)
    window_b, service_b, cfg_b, _b = _arm(tmp_path / "b", instance=inst_b)
    try:
        for window in (window_a, window_b):
            window.show()
            window.hide()
        rid_a = _send(window_a, service_a, "A 的活")
        rid_b = _send(window_b, service_b, "B 的活")
        session_a = window_a.current_session_id()
        _finish(window_a, service_a, rid_a)
        _finish(window_b, service_b, rid_b)

        assert len(host_a.bubbles) == 1, host_a.bubbles
        assert len(host_b.bubbles) == 1, host_b.bubbles
        session_b = window_b.current_session_id()
        host_a.bubbles[-1]["buttons"][0][1]()
        _pump_deferred()
        assert window_a.current_session_id() == session_a
        assert window_b.current_session_id() == session_b, "点 A 的泡不许动 B 的面板"
    finally:
        for window in (window_a, window_b):
            try:
                window._release()
            except RuntimeError:
                pass
        _pump_deferred()


def test_a_pet_that_is_gone_says_nothing(tmp_path):
    """发起这一轮的那只宠已经不在（没有可冒泡的宿主）：一句都不说，也不崩。"""
    instance = _PetInstance(None, _PetShell(), None)
    window, service, cfg, _instance = _arm(tmp_path, instance=instance)
    try:
        assert voice_mod.voice_for(instance) is None, "没有说话的那只宠就不加代言层"
        window.show()
        window.hide()
        rid = _send(window, service, "做件事")
        _finish(window, service, rid)
        assert len(_calls(instance)) == 1, "通知照旧走系统通道"
    finally:
        window._release()
        _pump_deferred()


def test_the_overlay_topology_reaches_the_sprite_that_started_the_turn(tmp_path):
    """overlay：按 slot 取**这一只**的呈现器，泡冒在它头上（不是主宠）。"""
    sprite = object()
    host = _PetHost()
    overlay = _SpriteOverlay({7: sprite, ("host", sprite): host})
    instance = _PetInstance(None, _PetShell(overlay), None, slot_id=7)
    voice = voice_mod.voice_for(instance)
    assert voice is not None
    assert voice.say("整理好了，点我看") is True
    assert overlay.presented and all(
        s is sprite for s in overlay.presented), "必须按 slot 找到发起这一轮的 sprite"
    assert host.last_text() == "整理好了，点我看"


def test_the_overlay_main_pet_clears_the_sticky_book_that_lives_on_the_shell(tmp_path):
    """overlay 主宠那条泡的 sticky 账记在**壳**上：收起必须走壳，否则会被恢复挂回来。"""
    bubble = _BubbleStub()

    class _Follower:
        pass

    follower = _Follower()
    follower.bubble = bubble

    class _ShellLike:
        def __init__(self):
            self._sticky_text = ""
            self.hidden = 0

        def hide_bubble(self):
            self.hidden += 1
            self._sticky_text = ""

    class _PresenterLike:
        def __init__(self, shell):
            self._shell = shell
            self._sprite = object()
            self.bubbles = []

        def show_bubble(self, text, duration_ms=3200, *, buttons=None, **_kwargs):
            self.bubbles.append(str(text))
            bubble._raw_text = str(text)
            if buttons:
                self._shell._sticky_text = str(text)
            return True

        def hide_bubble(self):        # 子宠/主宠的 per-sprite 收口
            bubble.dismiss()

    shell = _ShellLike()
    host = _PresenterLike(shell)
    instance = _PetInstance(None, _PetShell(), host)
    voice = voice_mod.voice_for(instance)
    assert voice is not None
    assert voice.say("整理好了", lambda: None) is True
    assert shell._sticky_text == "整理好了"

    assert voice.dismiss("整理好了") is True
    assert shell.hidden == 1, "壳上的 sticky 账必须由壳自己清"
    assert shell._sticky_text == ""


def test_dismissing_never_steals_another_bubble(tmp_path):
    """现在挂的是别人的提醒（sticky 文案对不上）：一句话都不动。"""
    host = _PetHost()
    host._sticky_text = "审批：同意/拒绝"
    host._speech_bubble._raw_text = "审批：同意/拒绝"
    voice = voice_mod.voice_for(_PetInstance(None, _PetShell(), host))
    assert voice is not None
    assert voice.dismiss("整理好了") is False
    assert host.hidden == 0


def test_both_render_topologies_still_expose_the_seams_this_module_uses():
    """两个拓扑的接缝都还在（改名就红，绝不静默退化）。"""
    from pet.overlay_shell import OverlayShell, _SpriteServicePresenter
    from pet.window import PetWindow

    assert callable(getattr(PetWindow, "show_bubble", None))
    assert callable(getattr(PetWindow, "hide_bubble", None))
    assert callable(getattr(OverlayShell, "_sprite_for_slot", None))
    assert callable(getattr(OverlayShell, "sprite_presenter", None))
    assert callable(getattr(_SpriteServicePresenter, "show_bubble", None))


# ============================================================ 5. 第二轮复审返工

class _QtPetHost(QWidget):
    """**真 Qt** 宿主（只用来演"窗口被销毁之后"）：形状与 `PetWindow` 一致。"""

    def __init__(self) -> None:
        super().__init__()
        self.bubbles: list[str] = []
        self.hidden = 0
        self._sticky_text = ""

    def show_bubble(self, text, duration_ms=3200, *, buttons=None, **_kwargs) -> bool:
        self.bubbles.append(str(text))
        if buttons:
            self._sticky_text = str(text)
        return True

    def hide_bubble(self) -> None:
        self.hidden += 1
        self._sticky_text = ""


class _FakeTimer:
    """`QTimer.singleShot` 的替身：只记下"几分钟后要跑哪个回调"，由用例决定何时到点。"""

    calls: list = []

    @staticmethod
    def singleShot(delay_ms, callback) -> None:  # noqa: N802 - 与 Qt 同名
        _FakeTimer.calls.append((int(delay_ms), callback))


def _spin(seconds: float) -> None:
    """只等（真定时器用）：泵事件到点为止，不猜某一帧已经过了。"""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)


def test_the_pet_speaks_through_the_host_that_exists_now(tmp_path):
    """P2-14：宿主重建之后，代言必须找**现在这只**宠，而不是构造时缓存的那一只。"""
    old_host, new_host = _PetHost(), _PetHost()
    instance = _PetInstance(None, _PetShell(), old_host)
    voice = voice_mod.voice_for(instance)
    assert voice is not None
    instance.win = new_host                     # 切角色 / 重建窗口 = 换了一只宿主
    assert voice.say("整理好了") is True
    assert new_host.last_text() == "整理好了"
    assert old_host.bubbles == [], "旧宿主已经不在，一个字都不许冒到它头上"


def test_a_vanished_host_is_not_frozen_into_permanent_silence(tmp_path):
    """P2-14 的后半：宿主一时取不到（关掉/重建中）也不许把"没宿主"缓存成永久静音。"""
    host = _PetHost()
    instance = _PetInstance(None, _PetShell(), host)
    voice = voice_mod.voice_for(instance)
    instance.win = None
    assert voice.say("整理好了") is False, "这一句确实没有人可冒"
    instance.win = host
    assert voice.say("整理好了") is True, "宿主回来了就必须重新说话"
    assert host.last_text() == "整理好了"


def test_the_first_timer_never_takes_down_the_second_bubble(tmp_path, monkeypatch):
    """P2-6：两句同文案前后脚上屏（6 秒内都说「整理好了」）时，第一条的定时器不许
    收掉第二条——每次 `say` 带序号，收起前核对序号，不是核对文案。"""
    host = _PetHost()
    voice = voice_mod.voice_for(_PetInstance(None, _PetShell(), host))
    _FakeTimer.calls = []
    monkeypatch.setattr(voice_mod, "QTimer", _FakeTimer)
    assert voice.say("整理好了") is True
    assert voice.say("整理好了") is True
    assert len(_FakeTimer.calls) == 2, _FakeTimer.calls
    _FakeTimer.calls[0][1]()                    # 第一条的 6 秒到点（第二条已经在屏上）
    assert host.hidden == 0, "第二条是同文案的**新**泡，不许被第一条的定时器收掉"
    _FakeTimer.calls[1][1]()                    # 第二条的到时
    assert host.hidden == 1, "第二条到点要自己收（自动收起不能被这条修没了）"


def test_clicking_an_older_bubble_does_not_take_down_the_newer_one(tmp_path):
    """P2-6 的另一半：点旧泡上的按钮只许办它自己那件事，不许收掉新泡。"""
    host = _PetHost()
    voice = voice_mod.voice_for(_PetInstance(None, _PetShell(), host))
    assert voice.say("整理好了", lambda: None) is True
    assert voice.say("整理好了", lambda: None) is True
    host.bubbles[0]["buttons"][0][1]()          # 用户点的是**旧**那颗
    assert host.hidden == 0, "旧泡的按钮不许把新泡收掉"
    host.bubbles[1]["buttons"][0][1]()
    assert host.hidden == 1


def test_a_bubble_is_taken_down_when_its_own_time_is_up(tmp_path):
    """真定时器（不是替身）：到点自己收，且只收自己那条。"""
    host = _PetHost()
    voice = voice_mod.voice_for(_PetInstance(None, _PetShell(), host))
    assert voice.say("整理好了", duration_ms=1000) is True
    _spin(0.6)                                  # 两句错开 0.6 秒（不然两个定时器同一拍到点）
    assert voice.say("整理好了", duration_ms=1000) is True
    _spin(0.6)                                  # 第一条（t≈1.0s）到点，第二条（t≈1.6s）还没
    assert host.hidden == 0, "第一条的定时器不许收掉第二条"
    assert _pump_until(lambda: host.hidden >= 1, 5.0), "第二条到点要自己收"


def test_a_card_whose_python_id_was_recycled_still_speaks(tmp_path, monkeypatch):
    """P2-5：去重不许按 `id()`——卡被回收后那个整数会复用到新卡上，新卡就被静默跳过。

    CPython 的真实 id 复用不可控（要赌分配器），所以这里把"两张不同的卡算出同一个
    id"直接注进模块（这正是复用发生时的等价条件）：判据必须是**对象身份**。
    """
    from pet.assistant.write_confirm import WriteConfirmStrip

    host = _PetHost()
    window, service, cfg, instance = _arm(
        tmp_path, instance=_PetInstance(None, _PetShell(), host))
    real_id = id
    monkeypatch.setattr(
        voice_mod, "id",
        lambda obj: 4242 if isinstance(obj, WriteConfirmStrip) else real_id(obj),
        raising=False)
    try:
        window.show()
        window.hide()
        bridge = window._make_write_bridge()
        bridge.asked.emit(write_confirm_mod._Pending(
            token="t5", tool="fs_write", kind="write"))
        assert _pump_until(lambda: len(host.bubbles) == 1, 10.0), host.bubbles
        # 第二张卡（**另一个对象**，但算出来的 id 与第一张相同 = 复用发生时的等价条件）
        bridge.asked.emit(write_confirm_mod._Pending(
            token="t6", tool="fs_write", kind="write"))
        assert _pump_until(lambda: len(host.bubbles) == 2, 10.0), (
            f"第二张卡（id 被复用）必须照样冒一句，不许被静默跳过：{host.bubbles}")
        bridge.cancel("test-over")
    finally:
        window._release()
        _pump_deferred()


def test_the_exec_approval_card_has_no_seam_into_the_pet(tmp_path):
    """P2-4 选 (b) 的**口径钉子**：执行授权那句结构上进不了这条缝。

    两件事同时成立才看得见一张卡：① 它以**面板**为 Qt 父对象建出来（`QEvent.ChildAdded`
    只发给父对象）② 它的类型在 `_confirm_card_types()` 里。生产执行确认卡两条都不满足：
    `exec_runtime._default_broker` 只给 `surface_provider`、不给 `parent_provider`
    ⇒ 卡是独立顶层窗（`parent() is None`），而类型元组里只有写授权那一种。

    这条用例在任一条被改掉时变红——那就是"该把执行授权也接进来、并把
    `docs/BACKLOG.md` 的条目删掉"的信号。今天它钉的是**如实不覆盖**。
    """
    from pet.chat.exec_runtime import _default_broker
    from tests.test_agent_exec_confirm_ui import _presentation

    broker = _default_broker(None)
    inner = getattr(broker, "_inner", broker)
    assert getattr(inner, "_parent_provider", None) is None, (
        "生产执行确认面不提供父窗 ⇒ 卡片永远不会成为面板的子对象")

    host = _PetHost()
    window, service, cfg, instance = _arm(
        tmp_path, instance=_PetInstance(None, _PetShell(), host))
    dialog = None
    try:
        window.show()
        window.hide()                           # 面板收着 = 换作写授权就会说话
        from pet.chat.exec_confirm import ExecConfirmDialog

        dialog = ExecConfirmDialog(
            _presentation(request_id="req-exec"), digest_hint="d", parent=None)
        dialog.show()
        app.processEvents()
        assert dialog.parent() is None, "卡是顶层窗：面板的 ChildAdded 缝看不到它"
        assert not isinstance(dialog, voice_mod._confirm_card_types()), (
            "类型元组只声明了写授权，执行授权不在这里")
        assert host.bubbles == [], "结构上看不到，就一个字都不该冒（不许假装覆盖）"
    finally:
        if dialog is not None:
            dialog.close()
            dialog.deleteLater()
        window._release()
        _pump_deferred()


def test_nothing_is_touched_after_the_window_that_owns_the_bubble_is_gone(tmp_path):
    """Qt 生命周期：窗口销毁之后，代言一个字都不许再说、也不许把异常扔给调用方。"""
    import shiboken6

    host = _QtPetHost()
    instance = _PetInstance(None, _PetShell(), host)
    voice = voice_mod.voice_for(instance)
    assert voice is not None
    assert voice.say("整理好了") is True
    host.deleteLater()
    _pump_deferred()
    assert not shiboken6.isValid(host), "宿主必须真的没了，这条用例才有意义"
    assert voice.say("整理好了") is False
    assert voice.dismiss("整理好了") is False
    assert voice.say_approval(lambda: None) is False


def test_the_guard_goes_quiet_after_the_panel_it_watches_is_destroyed(tmp_path):
    """Qt 生命周期：面板销毁之后，守卫既不许再冒泡，也不许去碰已删的 QObject。"""
    import shiboken6
    from PySide6.QtCore import QEvent

    host = _PetHost()
    window, service, cfg, instance = _arm(
        tmp_path, instance=_PetInstance(None, _PetShell(), host))
    watcher = window._pet_voice_watch
    assert watcher is not None
    window.show()
    window.hide()
    window._release()
    _pump_deferred()
    assert not shiboken6.isValid(window), "面板必须真的销毁了，这条用例才有意义"
    spoken = len(host.bubbles)
    # 迟到的子对象事件（面板已经没了）：只许安静返回 False，不许冒泡、不许抛
    assert watcher.eventFilter(_PetHost(), QEvent(QEvent.Type.ChildAdded)) is False
    assert len(host.bubbles) == spoken, "面板都销毁了，守卫不许再让桌宠说话"
    watcher.stop()                              # 幂等：再摘一次也不许炸
