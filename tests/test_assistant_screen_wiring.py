# -*- coding: utf-8 -*-
"""助手回合真的「能看屏」：屏幕感知适配器的注入、线程、顺序与生命周期。

本批只做接线（4.5.0 助手看屏）：`turn.prepare_turn` 在**助手回合**装配抓屏适配器
并交给 `build_agent_runtime`，所以 `screen_ocr` / `screen_look` 真的出现在助手
运行环境的工具面上。四组判据，全部用假宿主，**不抓真实屏幕**：

1. **装配**：助手回合有 `screen_ocr`/`screen_look`；装配不到（没有 QApplication /
   不在 GUI 线程 / 工厂返回空）与**非注入**路径（`build_agent_runtime` 默认）一个
   屏幕工具都没有；
2. **线程**：worker 线程发起一次 `screen_ocr`，抓屏（grabber）落在 **GUI 线程**；
3. **顺序**：隐藏自家窗口 → 等一帧 → 抓屏 → 还原，抓屏失败也照样还原；
4. **生命周期**：一个回合一个适配器、互不共享可变状态、回合结束随运行环境释放；
   注入本身不新增常驻线程/定时器。

降级逐条都可读：没有 GUI、屏幕取不到、OCR 引擎缺席、偏好（vision 模块）未激活
——每一种都给出一句人话或一个明确缺席的工具，**不静默假装成功**。
"""

from __future__ import annotations

import gc
import os
import threading
import time
import weakref

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QRect, QTimer  # noqa: E402
from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import screen as assistant_screen  # noqa: E402
from pet.assistant import turn as asst_turn  # noqa: E402
from pet.chat import agent_tools as at  # noqa: E402
from pet.config import Config  # noqa: E402


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


# ---------------------------------------------------------------- 假宿主


class _FakeHider:
    """只记顺序的宿主：真正的隐藏/还原由 `WindowHider` 负责，这里只要证据。"""

    def __init__(self, events):
        self.events = events
        self.hidden = 0
        self.restored = 0

    def hide_all(self):
        self.events.append("hide_all")
        self.hidden += 1

    def restore_all(self):
        self.events.append("restore_all")
        self.restored += 1


class _FakeScreen:
    """逻辑 1920×1080、dpr 1.0 的假屏幕（不碰真实显示器）。"""

    def geometry(self):
        return QRect(0, 0, 1920, 1080)

    def devicePixelRatio(self):
        return 1.0


def _image(width: int = 64, height: int = 48) -> QImage:
    image = QImage(width, height, QImage.Format.Format_RGB32)
    image.fill(0xFF3366)
    return image


def _access(*, events=None, grab_error=None):
    """造一个助手侧适配器：hider/screen/settler/grabber 全部是假的。"""
    events = [] if events is None else events
    hider = _FakeHider(events)

    def _settle(screen):
        events.append("settle")

    def _grab(screen):
        events.append("grab")
        if grab_error is not None:
            raise grab_error
        return _image()

    access = assistant_screen.AssistantScreenAccess(
        hider_factory=lambda: hider,
        grabber=_grab,
        screen_getter=lambda: _FakeScreen(),
        settler=_settle,
    )
    return access, events, hider


def _cfg(tmp_path, name: str = "cfg") -> Config:
    cfg = Config(base=tmp_path / name)
    cfg.set("chat_agent_tools", True)
    cfg.set("chat_agent_write_enabled", False)
    cfg.set("chat_agent_exec", False)
    cfg.set("chat_memory_enabled", False)
    cfg.set("chat_auto_compact", False)
    return cfg


def _run_in_worker(fn, qt_app, *, timeout: float = 20.0):
    """在 worker 线程跑 `fn`，主线程泵事件（BlockingQueuedConnection 需要）。"""
    outcome: dict = {}
    done = threading.Event()

    def target():
        try:
            outcome["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - 原样抛回主线程
            outcome["error"] = exc
        finally:
            done.set()

    thread = threading.Thread(target=target, name="assistant-screen-worker", daemon=True)
    thread.start()
    deadline = time.monotonic() + timeout
    while not done.wait(0.005):
        qt_app.processEvents()
        if time.monotonic() > deadline:
            break
    thread.join(5.0)
    assert done.is_set(), "worker 线程没有在预算内完成（GUI 线程没在派发事件？）"
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


def _live_accesses() -> int:
    count = 0
    for obj in gc.get_objects():
        try:
            if isinstance(obj, assistant_screen.AssistantScreenAccess):
                count += 1
        except ReferenceError:
            continue
    return count


# ---------------------------------------------------------------- 1. 装配面


def test_assistant_turn_exposes_screen_tools(tmp_path, qt_app):
    """助手回合的运行环境里真的出现 screen_ocr / screen_look。"""
    plan = asst_turn.prepare_turn(_cfg(tmp_path), user_text="看看我屏幕上写了什么")
    assert plan.runtime is not None
    access = plan.runtime.screen_access
    assert isinstance(access, assistant_screen.AssistantScreenAccess)
    assert access.closed is False

    names = set(at.agent_registry(plan.runtime).names)
    assert {"screen_ocr", "screen_look"} <= names, f"助手工具面缺屏幕工具：{sorted(names)}"


def test_assistant_turn_without_an_adapter_has_no_screen_tools(tmp_path, qt_app, monkeypatch):
    """装配不到适配器时（没有 GUI / 不在 GUI 线程）一个屏幕工具都不挂。"""
    monkeypatch.setattr(
        assistant_screen, "build_screen_access", lambda **kwargs: None)
    plan = asst_turn.prepare_turn(_cfg(tmp_path), user_text="看看我屏幕上写了什么")
    assert plan.runtime is not None
    assert plan.runtime.screen_access is None
    names = set(at.agent_registry(plan.runtime).names)
    assert "screen_ocr" not in names
    assert "screen_look" not in names


def test_default_agent_runtime_keeps_no_screen_tools(tmp_path):
    """非注入的既有装配点（普通 AI / 角色扮演 / 调度器 / 测试）逐调用不变。"""
    runtime = at.build_agent_runtime(_cfg(tmp_path), "")
    assert runtime is not None
    assert runtime.screen_access is None
    names = set(at.agent_registry(runtime).names)
    assert "screen_ocr" not in names
    assert "screen_look" not in names


def test_prepare_turn_for_a_non_assistant_session_does_not_inject(tmp_path, qt_app):
    """同一个装配口，非助手命名空间的会话拿不到抓屏适配器（角色扮演那一份不变）。"""
    from pet.chat.models import ChatSession

    session = ChatSession.create("shenshen", "provider-1", "")
    plan = asst_turn.prepare_turn(_cfg(tmp_path), user_text="你好", session=session)
    assert plan.runtime is not None
    assert plan.runtime.screen_access is None
    names = set(at.agent_registry(plan.runtime).names)
    assert "screen_ocr" not in names
    assert "screen_look" not in names


def test_release_tolerates_objects_without_close():
    """释放是旁路：没有 `close` 的对象（None / 别人的适配器）不该让收口路径炸。"""
    assistant_screen.release(None)
    assistant_screen.release(object())


def test_screen_look_follows_the_vision_module_gate(tmp_path, qt_app):
    """vision 模块未激活：screen_ocr 还在，screen_look 明确缺席（不是假装能看）。"""
    from pet import feature_activation as fa

    fa.freeze_snapshot_for_tests({"chat"})
    plan = asst_turn.prepare_turn(_cfg(tmp_path), user_text="看看我屏幕上写了什么")
    assert plan.runtime is not None
    assert plan.runtime.screen_access is not None
    names = set(at.agent_registry(plan.runtime).names)
    assert "screen_ocr" in names
    assert "screen_look" not in names


def test_build_screen_access_refuses_without_a_gui_application():
    """没有 QApplication：不注入，并给出可读原因（不抛、不假装成功）。"""
    assert assistant_screen.gui_unavailable_reason(app=None) == (
        assistant_screen.REASON_NO_QAPPLICATION)
    assert assistant_screen.build_screen_access(app=None) is None


def test_build_screen_access_refuses_a_non_gui_application():
    """进程里只有 QCoreApplication 这类没有屏幕的应用对象：同样不注入。"""
    assert assistant_screen.gui_unavailable_reason(app=object()) == (
        assistant_screen.REASON_NO_GUI_APPLICATION)
    assert assistant_screen.build_screen_access(app=object()) is None


def test_build_screen_access_refuses_off_the_gui_thread(qt_app, monkeypatch):
    """worker 线程里不建 Qt 对象（也就不会有一个跨线程亲和性的抓屏器）。"""
    constructions = []
    original = assistant_screen.AssistantScreenAccess.__init__

    def record_construction(self, *args, **kwargs):
        constructions.append(threading.get_ident())
        original(self, *args, **kwargs)

    monkeypatch.setattr(assistant_screen.AssistantScreenAccess,
                        "__init__", record_construction)
    reason = _run_in_worker(
        lambda: assistant_screen.gui_unavailable_reason(), qt_app)
    built = _run_in_worker(lambda: assistant_screen.build_screen_access(), qt_app)
    assert reason == assistant_screen.REASON_NOT_GUI_THREAD
    assert built is None
    assert constructions == [], "worker 线程不该造出任何适配器"

    access = assistant_screen.build_screen_access()
    assert isinstance(access, assistant_screen.AssistantScreenAccess)
    assert constructions == [threading.get_ident()]
    assert assistant_screen.gui_unavailable_reason() == ""


def test_build_screen_access_adds_no_resident_threads_or_timers(qt_app):
    """注入本身不起线程、不起定时器（只有那个 QObject 跳板）。"""
    threads_before = threading.active_count()
    timers_before = len(qt_app.findChildren(QTimer))
    access = assistant_screen.build_screen_access()
    assert isinstance(access, assistant_screen.AssistantScreenAccess)
    assert threading.active_count() == threads_before
    assert len(qt_app.findChildren(QTimer)) == timers_before


# ---------------------------------------------------------------- 2. 线程


def test_screen_ocr_capture_runs_on_the_gui_thread(tmp_path, qt_app, monkeypatch):
    """worker 线程发起的 screen_ocr：grabber 在 GUI 线程上执行（经 marshal）。"""
    monkeypatch.setattr(
        "pet.screen_capture.actions.resolve_ocr_engine",
        lambda: (lambda image: "第一行\n第二行"),
    )
    gui_thread = threading.get_ident()
    grabbed: list[int] = []

    access = assistant_screen.AssistantScreenAccess(
        hider_factory=lambda: _FakeHider([]),
        grabber=lambda screen: grabbed.append(threading.get_ident()) or _image(),
        screen_getter=lambda: _FakeScreen(),
        settler=lambda screen: None,
    )
    runtime = at.build_agent_runtime(_cfg(tmp_path), "", screen_access=access)
    assert runtime is not None

    outcome = _run_in_worker(
        lambda: at.agent_registry(runtime).run("screen_ocr", {}), qt_app)

    assert outcome.ok is True
    assert "第一行" in outcome.text
    assert grabbed == [gui_thread], f"抓屏没有落在 GUI 线程：{grabbed} vs {gui_thread}"


# ---------------------------------------------------------------- 3. 顺序


def test_capture_hides_then_settles_then_grabs_then_restores(qt_app):
    """顺序：隐藏自家窗口 → 等一帧 → 抓屏 → 还原。"""
    access, events, hider = _access()
    frame = access.capture(None)
    assert events == ["hide_all", "settle", "grab", "restore_all"]
    assert (hider.hidden, hider.restored) == (1, 1)
    assert (frame.width, frame.height) == (64, 48)


def test_capture_restores_own_windows_even_when_the_grab_fails(qt_app):
    """抓屏炸了也必须还原：`finally` 里那一步不是装饰。"""
    access, events, hider = _access(grab_error=RuntimeError("抓屏炸了"))
    with pytest.raises(RuntimeError):
        access.capture(None)
    assert events == ["hide_all", "settle", "grab", "restore_all"]
    assert hider.restored == 1


# ---------------------------------------------------------------- 4. 降级（可读）


def test_screen_ocr_engine_missing_is_a_readable_failure(tmp_path, qt_app, monkeypatch):
    """本地 OCR 引擎缺席：工具照挂，一次调用给一句人话（不静默成功）。"""
    monkeypatch.setattr("pet.screen_capture.actions.resolve_ocr_engine", lambda: None)
    access, _events, _hider = _access()
    runtime = at.build_agent_runtime(_cfg(tmp_path), "", screen_access=access)
    assert runtime is not None

    outcome = at.agent_registry(runtime).run("screen_ocr", {})
    assert outcome.ok is False
    assert outcome.code == "screen_ocr_unavailable"
    assert "尚未接入" in outcome.text


def test_screen_unavailable_is_a_readable_failure(tmp_path, qt_app):
    """取不到屏幕（无显示器 / 屏幕插拔）：同样是可读失败，不是假成功。"""
    access = assistant_screen.AssistantScreenAccess(
        hider_factory=lambda: _FakeHider([]),
        grabber=lambda screen: _image(),
        screen_getter=lambda: None,
        settler=lambda screen: None,
    )
    runtime = at.build_agent_runtime(_cfg(tmp_path), "", screen_access=access)
    assert runtime is not None

    outcome = at.agent_registry(runtime).run("screen_ocr", {})
    assert outcome.ok is False
    assert outcome.code == "screen_capture_failed"
    assert "没有可用的屏幕" in outcome.text


def test_capture_failure_through_the_tool_is_readable(tmp_path, qt_app):
    """grabber 抛异常：经 marshal 回到 worker 线程后收口成一句人话 + 已知原因码。"""
    access, events, _hider = _access(grab_error=RuntimeError("抓屏炸了"))
    runtime = at.build_agent_runtime(_cfg(tmp_path), "", screen_access=access)
    assert runtime is not None

    outcome = at.agent_registry(runtime).run("screen_ocr", {})
    assert outcome.ok is False
    assert outcome.code == "screen_capture_failed"
    assert "截取屏幕失败" in outcome.text
    assert events[-1] == "restore_all"


# ---------------------------------------------------------------- 5. 生命周期


def test_each_turn_owns_its_adapter_and_its_state(tmp_path, qt_app):
    """一个回合一个适配器：两个回合不共享对象、不共享抓屏额度，互不连坐。"""
    first = asst_turn.prepare_turn(_cfg(tmp_path, "cfg-a"), user_text="第一句")
    second = asst_turn.prepare_turn(_cfg(tmp_path, "cfg-b"), user_text="第二句")
    first_access = first.runtime.screen_access
    second_access = second.runtime.screen_access
    assert isinstance(first_access, assistant_screen.AssistantScreenAccess)
    assert isinstance(second_access, assistant_screen.AssistantScreenAccess)
    assert first_access is not second_access
    assert first.runtime.screen_budget is not second.runtime.screen_budget

    first_access.close()
    assert first_access.closed is True
    assert second_access.closed is False


def test_released_adapter_refuses_with_a_readable_reason(tmp_path, qt_app):
    """回合收口后的迟到调用：明确拒绝并说明「这一回合已经结束」，不是假装抓到了。"""
    plan = asst_turn.prepare_turn(_cfg(tmp_path), user_text="看看屏幕")
    access = plan.runtime.screen_access
    access.close()

    outcome = at.agent_registry(plan.runtime).run("screen_ocr", {})
    assert outcome.ok is False
    assert outcome.code == "screen_capture_failed"
    assert "已经结束" in outcome.text


def test_dropping_the_turn_releases_the_gui_object(tmp_path, qt_app):
    """回合结束（运行环境被丢下）时适配器与它的 QObject 跳板一起释放，不堆积。"""
    gc.collect()
    baseline = _live_accesses()
    plan = asst_turn.prepare_turn(_cfg(tmp_path, "cfg-rel"), user_text="看看屏幕")
    access = plan.runtime.screen_access
    invoker_ref = weakref.ref(access._invoker)  # noqa: SLF001 - 只为证明它真的被释放
    assert _live_accesses() == baseline + 1

    del plan, access
    gc.collect()

    assert _live_accesses() == baseline, "回合结束后适配器还在（泄漏）"
    assert invoker_ref() is None, "回合结束后 GUI 跳板还在（泄漏）"


def test_tools_switched_off_do_not_keep_an_adapter_alive(tmp_path, qt_app):
    """工具总开关关掉：没有运行环境，也就不留一个没人消费的抓屏器。"""
    gc.collect()
    baseline = _live_accesses()
    cfg = _cfg(tmp_path, "cfg-off")
    cfg.set("chat_agent_tools", False)

    plan = asst_turn.prepare_turn(cfg, user_text="看看屏幕")
    assert plan.runtime is None
    gc.collect()
    assert _live_accesses() == baseline
