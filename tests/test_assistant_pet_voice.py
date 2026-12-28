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
from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402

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


# ============================================================ 2. 交付那一句


# ============================================================ 3. 待批那一句


# ============================================================ 4. 多宠各说各的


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
