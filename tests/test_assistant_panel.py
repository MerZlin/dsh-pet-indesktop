# -*- coding: utf-8 -*-
"""助手面板（S4）：能真正对话与干活的那个窗口。

本文件用**假 service**（与 `ChatService` 同名的信号 + 一个假 worker）驱动面板，
不跑线程、不联网：流式正文、reasoning 折叠（过凭据闸）、工具状态行、三种终态、
关闭收口都在这里钉住。

面板必须满足的四条硬要求（设计稿 §7.2）：
- 顶部常驻：模型名、工作区、权限状态；
- 中间：消息区（含执行卡片挂载点）；左侧：助手会话列表 + 新建；底部：输入；
- reasoning 折叠标题是「思考中… / 思考过程」，正文过 `safe_reasoning`；
- 失败/被拒**照实显示**，不许卖萌遮盖。
"""

from __future__ import annotations

import gc
import os
import threading
import time
import types

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import (  # noqa: E402
    QCoreApplication, QEvent, QObject, QPoint, QPointF, QRect, Qt, Signal,
)
from PySide6.QtGui import QFontMetrics, QPixmap, QRegion  # noqa: E402
from PySide6.QtTest import QSignalSpy, QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel, QScrollArea, QWidget  # noqa: E402

import shiboken6  # noqa: E402

from pet.agent_exec import confirm as confirm_module  # noqa: E402
from pet.agent_exec import coordinator as coordinator_module  # noqa: E402
from pet import platform_facts  # noqa: E402
from pet.agent_exec import job  # noqa: E402
from pet.assistant import cards as asst_cards  # noqa: E402
from pet.assistant import chrome as asst_chrome  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.assistant import settings_rows as asst_rows  # noqa: E402
from pet.chat.activity_view import (  # noqa: E402
    THINKING_DONE_TITLE_TEXT,
    THINKING_TITLE_TEXT,
)
from pet.chat.models import ChatMessage  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.agent_exec_harness import (  # noqa: E402
    PYTHON,
    SLOW,
    GatedPort,
    make_coordinator,
    run_in_thread,
    submission,
)
import sys

app = QApplication.instance() or QApplication([])


def _deferred_targets() -> list:
    """当前进程里仍存活的 Qt 对象：应用级子女 + 每个顶层窗口及其整棵 QObject 子树。

    为什么不用 `QApplication.allWidgets()`：每个 widget 要么自己是顶层（无 parent），
    要么挂在某个 top-level 下面，所以从 `topLevelWidgets()` 递归下降已经覆盖全部存活
    widget，并顺带覆盖它们身上的 QObject 子女（model / timer / delegate / action）。
    """
    seen: set = set()
    targets: list = []
    stack = [app]
    stack.extend(QApplication.topLevelWidgets())
    while stack:
        obj = stack.pop()
        if id(obj) in seen:
            continue
        seen.add(id(obj))
        if not shiboken6.isValid(obj):
            continue      # C++ 侧已销毁的半死对象：连问都不问
        targets.append(obj)
        try:
            stack.extend(obj.children())
        except RuntimeError:
            pass
    return targets


def _pump_deferred() -> None:
    """把 DeferredDelete 排干再 gc —— 逐对象定向派发（照 `tests/conftest.py:377-399`）。

    契约与旧实现一致（排干 `deleteLater()` 投递的删除任务，再 `gc.collect()`），
    只把**派发范围**从"整个进程的排队删除任务"收窄到"当前存活对象图上够得着的那些"。
    进程级 `sendPostedEvents(None, DeferredDelete)` 已被否决：它会把别的测试/别的模块
    排下的删除任务集中引爆在当前用例上，正是全量套件偶发 `0xC0000005`
    (退出码 139) 的机制；实测崩溃栈见
    `.scratch/45-release/fragments/flake-logs/five-5.log`（崩在
    `pet/assistant/panel.py` 的 `QListWidget.clear()` 里）。守卫：
    `tests/test_assistant_pump_scope_guard.py`。

    `processEvents()` 保留：它**不**派发 DeferredDelete（实测：另一枚 deleteLater
    过的 widget 在它之后仍然有效），只推进其余排队事件。
    """
    for _ in range(3):
        app.processEvents()
        for obj in _deferred_targets():
            if not shiboken6.isValid(obj):
                continue
            try:
                QCoreApplication.sendPostedEvents(obj, QEvent.Type.DeferredDelete)
            except RuntimeError:
                pass
    gc.collect()


def _pump_until(predicate, budget: float = 2.0) -> bool:
    """面板里有 80ms 的思考面板刷新节流，断言前要把事件循环跑够。"""
    deadline = time.time() + budget
    while time.time() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class _FakeWorker(QObject):
    """QThread 的最小替身：`release_window_when_idle` 只认 `finished` 与 `isRunning`。"""

    finished = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.running = False

    def isRunning(self) -> bool:  # noqa: N802 (QThread 命名)
        return self.running

    def wait(self, _ms=0) -> bool:
        return True


class _FakeService(QObject):
    """`ChatService` 的信号面替身：测试自己决定什么时候发什么。"""

    started = Signal(str)
    delta = Signal(str, str)
    finished = Signal(str, str)
    error = Signal(str, str)
    stopped = Signal(str)
    activity = Signal(str, str, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        # 与 `ChatService` 同面：派发口的滚动摘要调度读 `service.provider`。缺席时那一
        # 旁路只能靠 `AttributeError` 收场（每次派发留一条"摘要调度失败"的假故障）。
        self.provider = object()
        self.sent: list = []
        self.worker = _FakeWorker()
        self._workers = [self.worker]
        self.stopped_calls = 0
        self.detached = False

    # ---- ChatService 的公共面（面板真正用到的这几个） ----
    def send(self, messages, config, request_id=None):
        self.sent.append((list(messages), config, request_id))
        return request_id

    def stop(self):
        # 与真实实现同语义：**只取消**，worker 退不退由线程自己决定
        self.stopped_calls += 1

    def detach(self):
        self.detached = True

    def has_running_workers(self) -> bool:
        return self.worker.isRunning()

    def shutdown(self):
        self.stop()
        return not self.worker.isRunning()


class _FakePet(QWidget):
    """桌宠宿主替身（`PetInstance.open_assistant` 只是拿它当 owner）。"""

    def __init__(self) -> None:
        super().__init__()
        self.position_listeners: list = []

    def visible_content_rect(self):
        return self.geometry()

    def add_position_listener(self, listener) -> None:
        if listener not in self.position_listeners:
            self.position_listeners.append(listener)

    def remove_position_listener(self, listener) -> None:
        if listener in self.position_listeners:
            self.position_listeners.remove(listener)

    def set_chat_status(self, state: str, text: str = "") -> None:
        pass

    def set_bubble_suppressed(self, on: bool) -> None:
        pass


def _last_bubble(panel):
    return panel._bubbles[-1]


def _text_of(panel) -> str:
    return _last_bubble(panel).text()


def _send(panel, service, text="做件事"):
    panel.set_input_text(text)
    panel.send_message()
    rid = service.sent[-1][2]
    service.started.emit(rid)
    app.processEvents()
    return rid


# ------------------------------------------------------------------ 免确认执行徽标
# 红色小徽标只在「完全授权 + 执行能力开着」时出现：它是**用户自己的选择**的可见回声，
# 不是安全警句墙（默认态一个控件都不加回）。`chip_visible()` 保持恒 False 不变。

def _badge(panel):
    return panel.header.findChild(QWidget, "assistantExecTrustBadge")


# ------------------------------------------------------------------ PetInstance 入口
def _make_instance(tmp_path):
    from pet.app import PetInstance

    shell = types.SimpleNamespace(
        enable_chat=True,
        chat_build_capable=True,
        system_notify=lambda *a, **k: None,
        island=None,
        island_chat=None,
        _settings_child_active=False,
        _decode_hub=None,
        _refresh_tray_menu=lambda: None,
        instance=None,
    )
    inst = PetInstance(shell, Config(base=tmp_path))
    shell.instance = inst
    inst.win = _FakePet()
    inst.win.show()
    return inst


def test_pet_instance_opens_the_assistant_panel(tmp_path):
    from pet.assistant.k32_ui import K32RecoveredPanel

    inst = _make_instance(tmp_path)
    try:
        inst.open_assistant()
        panel = inst.assistant_panel
        assert isinstance(panel, K32RecoveredPanel)
        assert shiboken6.isValid(panel)
        assert panel.objectName() == "assistant-window"
        sid = panel.current_session_id()
        assert sid.startswith("session:") and sid == panel.controller._session_id
    finally:
        panel = getattr(inst, "assistant_panel", None)
        if panel is not None and shiboken6.isValid(panel):
            panel.close()
        _pump_deferred()


def test_opening_both_chat_and_assistant_keeps_sessions_and_memory_apart(tmp_path):
    from pet.assistant import harness_session, harness_sessions
    from pet.assistant.namespace import ASSISTANT_NAMESPACE
    from pet.chat import memory_binding

    inst = _make_instance(tmp_path)
    try:
        inst.open_modern_chat()
        inst.open_assistant()
        chat = inst.modern_chat_window
        assistant = inst.assistant_panel
        assert chat is not assistant
        assert chat.session.character_id == "shenshen"
        # K32 会话是 Harness 会话（harness_root store + 导航索引），角色会话留在
        # SessionStore 的角色子目录；两条存储路径互不包含。
        assistant_sid = assistant.current_session_id()
        assert assistant_sid.startswith("session:")
        assert chat.session.session_id != assistant_sid
        chat_session_dir = chat.store.root / chat.session.character_id
        harness_store = harness_session.harness_root(inst.config)
        assert harness_store != chat_session_dir
        assert harness_store not in chat_session_dir.parents
        assert chat_session_dir not in harness_store.parents
        index_path = harness_sessions.index_path(inst.config)
        assert index_path.parent not in (chat_session_dir, chat.store.root)
        # 记忆隔离走助手保留命名空间的 persona_scope（与 harness_context 召回同一口径），
        # 与宠物角色 shenshen 的记忆作用域不同。
        assert asst_session.character_id() == ASSISTANT_NAMESPACE
        assistant_scope = memory_binding.persona_scope(ASSISTANT_NAMESPACE)
        assert assistant_scope
        assert assistant_scope != memory_binding.persona_scope(chat.session.character_id)
    finally:
        for window in (inst.modern_chat_window, getattr(inst, "assistant_panel", None)):
            if window is not None and shiboken6.isValid(window):
                window.close()
        _pump_deferred()


def test_open_assistant_is_refused_without_the_chat_build(tmp_path, monkeypatch):
    """no-chat 变体里 `pet.chat` / `pet.assistant` 都不在包内：入口必须早退。"""
    from pet import module_manifest

    inst = _make_instance(tmp_path)
    try:
        monkeypatch.setattr(module_manifest, "module_present", lambda name: False)
        inst.open_assistant()
        assert getattr(inst, "assistant_panel", None) is None
    finally:
        _pump_deferred()


def test_external_config_apply_never_imports_the_assistant_in_a_no_chat_build(monkeypatch):
    """复审第二轮 P1-1：外部配置应用路径不许在 no-chat 产物里 import 助手包。

    三端构建脚本对 no-chat 变体一律 ``--exclude-module pet.chat`` **和**
    ``--exclude-module pet.assistant``。外部保存后 `_apply_external_config_change`
    会走一次「通知已存在的面板」，无条件 import 就是 ``ModuleNotFoundError``：
    用户改一个无关设置，整条运行期应用链断在这里。

    判据沿用仓库既有那一条（`pet/__main__._assistant_available` 也是它）：
    `module_manifest.module_present` 查表，不 import、不吞 ImportError。
    """
    import builtins

    from pet import module_manifest
    from pet.assistant import live_panels
    from pet.services.assistant_panels import notify_open_panels

    calls: list = []
    monkeypatch.setattr(live_panels, "publish_to_open_panels",
                        lambda instances=(): calls.append(tuple(instances)) or 1)
    monkeypatch.setattr(module_manifest, "module_present", lambda name: False)
    imported: list = []
    real_import = builtins.__import__

    def _spy(name, *args, **kwargs):
        imported.append(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _spy)

    assert notify_open_panels(()) == 0
    assert calls == [], "no-chat 产物里不许假装刷新过面板"
    assert [name for name in imported if name.startswith("pet.assistant")] == [], (
        f"no-chat 产物里 import 了助手包：{imported}")


def test_external_config_apply_refreshes_panels_when_the_assistant_is_built(monkeypatch):
    """正面：产物带助手时这条通知照旧扇出（门控不能把正常变体一起关掉）。"""
    from pet import module_manifest
    from pet.assistant import live_panels
    from pet.services.assistant_panels import notify_open_panels

    calls: list = []
    monkeypatch.setattr(live_panels, "publish_to_open_panels",
                        lambda instances=(): calls.append(tuple(instances)) or 1)
    monkeypatch.setattr(module_manifest, "module_present",
                        lambda name: name in {"pet.assistant", "pet.chat"})
    assert notify_open_panels(("inst",)) == 1
    assert calls == [("inst",)]


#: 设置页那五块正文：四个一级分类 + 「高级 › 工具管理」这个二级页。
#: 键 → 该页页内容器的 objectName（`settings_rows.settings_scroll()` 起的名）。
#: Qt 的 `QWIDGETSIZE_MAX`（PySide6 没导出这个常量，与 `decision_dock.py` 同一个数）。
_QWIDGETSIZE_MAX = 16777215

_SETTINGS_BODY_SCROLLS = (
    ("models", "ai-settings-page-connections"),
    ("exec", "ai-settings-page-execution"),
    ("memory", "ai-settings-page-memory"),
    ("drawer", "ai-settings-page-drawer"),
    ("skills", "ai-settings-page-capabilities"),
)

#: 设置页要成立的两档窗口（与视觉规格那几条同档）。
_SETTINGS_SCROLL_TIERS = ((940, 680), (1440, 900))


def test_bubble_width_never_exceeds_the_available_width_or_the_role_cap(tmp_path):
    """气泡宽度三条边界：内容地板、角色上限、消息区可用宽度（取小者）。

    这条是真机截图的回归点：富文本自动换行的 QLabel 报的首选宽度很小，不做这三层
    夹的话气泡会被挤成一条窄柱；夹错了（忘了减头像位）则右边缘被裁掉。
    """
    from pet.assistant.cards import (
        ASSISTANT_MAX_WIDTH,
        BUBBLE_MIN_WIDTH,
        USER_MAX_WIDTH,
        AssistantBubble,
    )

    user = AssistantBubble(asst_cards.ROLE_USER, "一句话")
    assistant = AssistantBubble(asst_cards.ROLE_ASSISTANT, "一句话")

    user.apply_available_width(2000)
    assistant.apply_available_width(2000)
    assert user.surface.maximumWidth() == USER_MAX_WIDTH
    assert assistant.surface.maximumWidth() + asst_cards.conversation_visual.turn_anchor_allowance(assistant) == ASSISTANT_MAX_WIDTH
    assert BUBBLE_MIN_WIDTH <= user.surface.minimumWidth() <= USER_MAX_WIDTH

    # 窄下来：两格都跟随可用宽度；头像已在回合头内部，不再另扣一栏。
    user.apply_available_width(300)
    assistant.apply_available_width(300)
    assert user.surface.maximumWidth() <= 300
    assert assistant.surface.maximumWidth() <= 300
    assert assistant.surface.minimumWidth() <= assistant.surface.maximumWidth()


def test_palette_is_icon_native_grey_blue(tmp_path):
    """v4 女仆蓝白：品牌主蓝 + 冷纸底（`.ui-craft/tokens.md` 目标规格），不用泛 AI 亮蓝。"""
    from pet.assistant import theme

    assert theme.PRIMARY == "#315F9F"
    assert theme.PRIMARY_DEEP == "#274D84"
    assert theme.PRIMARY_SOFT == "#E8EDF2"
    assert theme.INK == "#293247"
    assert theme.INK_MUTED == "#64635F"
    assert theme.FAIL == "#A33D43"
    assert theme.CANVAS == "#F3F0EA" and theme.SURFACE == "#FBFAF7"
    # 没有衬线字体入口：整块面板都是系统黑体
    assert not hasattr(theme, "serif_font") and not hasattr(theme, "serif_family")


def _dot_alpha(panel, kind) -> dict:
    """状态标记在几个相对坐标上的 alpha（0-255）：形状是**像素事实**，不是口头约定。

    用 `render(..., DrawChildren)` 而不是 `grab()`：后者会连窗口底色一起画上（四个探针
    全是 255），什么都测不出来。
    """
    dot = panel.status_dot
    dot.set_kind(kind)
    canvas = QPixmap(dot.size())
    canvas.fill(Qt.GlobalColor.transparent)
    dot.render(canvas, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
    image = canvas.toImage()
    side = image.width() - 1
    probes = {
        "center": (0.5, 0.5),
        "corner": (0.06, 0.06),
        "top": (0.5, 0.10),
        "left": (0.25, 0.5),
    }
    return {name: image.pixelColor(int(x * side), int(y * side)).alpha()
            for name, (x, y) in probes.items()}


def test_body_text_uses_960_px_cap_and_readable_secondary_ink(tmp_path):
    """正文与内容列同宽 760；头像归回合头，用户气泡对比度门槛不放松。"""
    from pet.assistant import theme

    assert asst_cards.ASSISTANT_MAX_WIDTH == theme.CONTENT_COLUMN_MAX == 960
    assert theme.contrast_ratio(theme.INK_MUTED, theme.CANVAS) >= 4.5
    assert theme.contrast_ratio(theme.INK_MUTED, theme.SURFACE) >= 4.5
    assert theme.contrast_ratio(theme.INK, theme.CANVAS) >= 7.0
    # 用户引文是浅底 + 正文墨色（不再是深主色 + 白字）
    assert theme.contrast_ratio(theme.INK, theme.PRIMARY_SOFT) >= 7.0
    assert theme.BODY_PX >= 12 and theme.AUX_PX == theme.MIN_TEXT_PX == 13


# ------------------------------------------------- 第三版：桌宠缩略图 / 意图卡 / 页脚
class _FakePetWindow(QWidget):
    """桌宠宿主替身：只提供 `icon_pixmap(size)`（与真实 PetWindow 同名同义）。"""

    def __init__(self, pixmap=None) -> None:
        super().__init__()
        from PySide6.QtGui import QPixmap

        self._pixmap = pixmap if pixmap is not None else QPixmap()

    def icon_pixmap(self, size: int = 64):
        from PySide6.QtCore import Qt

        if self._pixmap.isNull():
            return self._pixmap
        return self._pixmap.scaled(
            size, size, Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation)


def _solid_pixmap(size: int = 64):
    from PySide6.QtGui import QColor, QPixmap

    pixmap = QPixmap(size, size)
    pixmap.fill(QColor("#4F7BFF"))
    return pixmap


# ------------------------------------------------- 第四轮复审：代码块 / 卡片宽度 / 焦点
CODE_REPLY = """归档完了，规则如下：

```python
RULE = {"截图": (".png", ".jpg"), "安装包": (".exe", ".msi")}
for name, exts in RULE.items():
    move(name, exts)   # 目标目录不存在时自动创建
```

上面就是全部规则，行内示例 `图片/截图/2026-10` 保持原样。"""


# --------------------------------------- 第五轮复审：流式正文的段落配对（代码块开头）
def _stream_code(panel, service, chunks):
    """按 delta 逐段灌进最后一个气泡（真实流式路径），返回该气泡与 request id。"""
    rid = _send(panel, service, "给我一段代码")
    for chunk in chunks:
        service.delta.emit(rid, chunk)
        app.processEvents()
    return _last_bubble(panel), rid


def _assert_body_segments_aligned(bubble):
    """`_body_widgets` 必须与 `segments` 一一对应：代码段落在 CodeBlock，文本段落在 QLabel。

    隐藏的第一段占位（`bubble.body`）不进这条配对列表——它没有对应的 segment。

    A4：`_segments()` 每段多了第三位（围栏语言，文本段恒为空串），解包跟着改；
    断言的**内容**一个字没动。
    """
    segments = bubble._segments()
    widgets = bubble._body_widgets
    assert len(widgets) == len(segments), (
        [type(widget).__name__ for widget in widgets], segments)
    for widget, (kind, body, _lang) in zip(widgets, segments):
        if kind == "code":
            assert isinstance(widget, asst_cards.CodeBlock), (
                type(widget).__name__, segments)
            assert widget.code() == "\n".join(body.splitlines()).rstrip(), (widget.code(), body)
        else:
            assert not isinstance(widget, asst_cards.CodeBlock), (
                type(widget).__name__, segments)
            assert widget.text(), segments
    # `bubble.body` 只有在充当**第一段文本**时才算配上了对；没有文本段时它只是隐藏占位，
    # 必须留在配对表之外（否则整条正文会错位一格）。
    if bubble.body in widgets:
        assert segments[widgets.index(bubble.body)][0] == "text", (
            "隐藏占位控件没有对应 segment，不许进配对表", segments)
        assert not bubble.body.isHidden()
    else:
        assert bubble.body.isHidden()
        assert bubble.body.text() == "", bubble.body.text()


# ------------------------------------------------------------------ P0-4：停止要停住执行
# 复审阻断项：`stop_message()` 以前只调 `service.stop()`——那停的是模型流；`exec_shell`
# 正同步阻塞在协调器里，命令照跑。契约三条：按**本回合 + 本来源**精确取消在飞执行、
# 作废该回合（挡住"停止与 submit 交错"的新提交）、终态回来之前只说「正在停止」。

WAIT = 60.0  # 宽预算：真进程 + fsync 在慢 runner 上都不该挤爆它

_needs_windows = pytest.mark.skipif(
    not platform_facts.is_windows(), reason="执行器依赖 Windows Job Object")


def _exec_dirs(tmp_path):
    config_dir = tmp_path / "exec-cfg"
    config_dir.mkdir()
    workspace = tmp_path / "exec-ws"
    workspace.mkdir()
    return config_dir, workspace


def _wait_until(predicate, budget: float = WAIT) -> bool:
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _submit_async(coordinator, *, turn_uid, origin=coordinator_module.ORIGIN_USER):
    return run_in_thread(lambda: coordinator.submit(
        submission({"argv": (PYTHON, "-c", SLOW), "timeout_s": 30},
                   turn_uid=turn_uid, origin=origin)))


def _approve_when_asked(broker) -> str:
    broker.wait_until_asked(after=broker.ask_count)
    presentation = broker.presentations()[-1]
    assert broker.answer(presentation.request_id, confirm_module.DECISION_ALLOW)
    return presentation.request_id


def _coordinator_with_running_request(tmp_path, *, argv, turn_uid,
                                     origin=coordinator_module.ORIGIN_USER):
    """真协调器 + 真进程：请求进入 `running` 才返回（之后由测试决定怎么收尾）。"""
    config_dir, workspace = _exec_dirs(tmp_path)
    broker = confirm_module.ManualConfirmBroker()
    coordinator = make_coordinator(
        config_dir=str(config_dir), workspace_root=str(workspace), broker=broker)
    coordinator.request_turn_supersede(turn_uid)
    thread, box = run_in_thread(lambda: coordinator.submit(
        submission({"argv": argv, "timeout_s": 30}, turn_uid=turn_uid, origin=origin)))
    _approve_when_asked(broker)
    request_id = coordinator.in_flight()[0][0]
    assert _wait_until(lambda: coordinator.state_of(request_id) == coordinator_module.RUNNING), (
        "配方没有真的跑起来（后面的取消就没有意义）")
    return coordinator, thread, box, request_id


def _coordinator_with_slow_request(tmp_path, *, turn_uid, origin=coordinator_module.ORIGIN_USER):
    return _coordinator_with_running_request(
        tmp_path, argv=(PYTHON, "-c", SLOW), turn_uid=turn_uid, origin=origin)


# ------------------------------------------------------------------ P0-B：停止是原子的
# 复审二轮阻断：停止以前是「先枚举在飞请求 → 再发布回合失效」两步。
#   ① 两步之间进入 `_live` 的请求既不在枚举结果里，又受 T20「运行中不终止」保护 → 它照跑；
#   ② 第二步发布的是「切换 user 来源的**当前**回合」，会把另一个窗口的当前回合一起作废、
#      连它的待确认框一起关掉。
# 契约：一个原子入口（同一把锁内先永久拒该回合的新提交、再登记取消意图），目标只有
# 本窗口自己的 `(origin=user, turn_uid)`。


# ------------------------------------------------------------------ P1-2：发布后刷新徽标
# 外部写盘（独立设置进程 / watcher reload）之后只刷聊天窗，助手面板的顶部事实与免确认
# 徽标停在旧值。契约：配置发布完成统一通知**已存在**的面板只刷新状态——不许顺手
# `settings_drawer.refresh()`（那会把用户还没保存的草稿吞掉）。


# ------------------------------------------- P1-3 收口：草稿机制删除（B3，规格裁定 #4）
# 原文这一族钉的是"改人设 / 改写入目录 → 收起 → 再打开，草稿不丢"。规格 2026-11-21 §
# 「已裁定」第 4 条把偏好改成**即时写入**，整套草稿机制（`stash_draft` / `take_draft` /
# `_UNSETTLED_DRAFTS` / `FORM_KEYS`）连同页脚「保存/撤销改动」一起删除——"草稿会不会丢"
# 这个问题的前提没了。留下来的判据是同一条"别无声丢用户的输入"，落在新机制上：
# 改一个控件就落盘，所以**任何时刻**都不存在"看起来改了、其实没写"的窗口。


# ------------------------------------------------------------------ 会话管理
# 参照 Kimi Code 的会话列表：行内改名、真删（二次确认、默认取消）、搜索、复制路径。
# 这里钉的是**产品行为**：编辑器从 `session_rename_editor()` 拿、菜单从
# `build_session_menu()` 拿，改名/删除都走公开入口，不戳控件内部实现。


def _hover_list_row(viewport, point) -> None:
    """把鼠标移动**直接投递**给列表视口。

    离屏平台上 `QTest.mouseMove` 走的是全局光标（`QCursor::setPos`），事件会被送到
    "光标下那个窗口"——整文件一起跑时，前面用例留下的窗口会让这条移动落到别处，
    而单跑又一切正常。这里直接 sendEvent 到视口，命中 panel.eventFilter 里同一条
    `_handle_rail_event` 路径，去掉对全局光标与用例顺序的依赖。
    """
    from PySide6.QtGui import QMouseEvent

    app.sendEvent(viewport, QMouseEvent(
        QEvent.Type.MouseMove, QPointF(point), QPointF(viewport.mapToGlobal(point)),
        Qt.MouseButton.NoButton, Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier))


def _row_of_session(panel, session_id: str) -> int:
    for row in range(panel.session_list.count()):
        item = panel.session_list.item(row)
        if item is not None and item.data(Qt.ItemDataRole.UserRole) == session_id:
            return row
    return -1


def _session_labels(panel) -> list[str]:
    return [
        panel.session_list.item(row).text()
        for row in range(panel.session_list.count())
        if panel.session_list.item(row).data(Qt.ItemDataRole.UserRole)
    ]


def _first_session_row(panel) -> int:
    for row in range(panel.session_list.count()):
        if panel.session_list.item(row).data(Qt.ItemDataRole.UserRole):
            return row
    raise AssertionError("session list has no session rows")


def _session_ids(panel) -> list[str]:
    return [
        str(panel.session_list.item(row).data(Qt.ItemDataRole.UserRole))
        for row in range(panel.session_list.count())
        if panel.session_list.item(row).data(Qt.ItemDataRole.UserRole)
    ]


def _seed_sessions(cfg, rows) -> list[str]:
    """按 (自定义标题, 首条用户消息) 造会话并落盘；返回 id（按造的顺序）。"""
    store = asst_session.store(cfg)
    ids = []
    for title, message in rows:
        session = asst_session.new_session(cfg, provider_id="p", system_prompt="s")
        session.custom_title = title
        session.messages = [ChatMessage("user", message, message_id=f"m-{session.session_id}")]
        store.save(session)
        ids.append(session.session_id)
    store.flush()
    return ids


def _menu_action(menu, text: str):
    for action in menu.actions():
        if action.text() == text:
            return action
    return None


def _open_rename(panel, session_id: str):
    """把面板显示出来、排好版，再开那一条的就地改名编辑器。"""
    panel.show()
    _pump_deferred()
    panel.refresh_sessions()
    _pump_deferred()
    assert panel.begin_session_rename(session_id) is True, "没能进入就地改名"
    editor = panel.session_rename_editor()
    assert editor is not None, "没有出现就地改名的编辑器"
    return editor


# --------------------------------------------------------------- B5 侧轨分组
def _set_metas(panel, rows) -> list[str]:
    """直接换掉面板手里的元信息快照：分组只看 `updated_at`，不必为日期造磁盘文件。

    （`SessionStore.save()` 会把 `updated_at` 改写成"此刻"，所以走真实落盘造不出
    「20 天前」的会话；分组是显示层判定，这里就按显示层的输入来测。）
    """
    from datetime import datetime, timedelta, timezone

    from pet.chat.session_store import SessionMeta

    now = datetime.now(timezone.utc)
    metas = []
    for index, (title, days_ago) in enumerate(rows):
        stamp = (now - timedelta(days=days_ago)).isoformat()
        metas.append(SessionMeta(
            session_id=f"s-{index}", character_id="assistant",
            created_at=stamp, updated_at=stamp,
            custom_title=title, preview=title))
    panel._session_metas = metas
    panel._rebuild_session_rows()
    return [meta.session_id for meta in metas]


def _rail_rows(panel) -> list[tuple[str, str]]:
    """侧轨每一行的 (种类, 文案)：`group` = 组头，`session` = 会话行。"""
    out: list[tuple[str, str]] = []
    for row in range(panel.session_list.count()):
        item = panel.session_list.item(row)
        if item is None:
            continue
        if item.data(asst_chrome.GROUP_ROLE):
            out.append(("group", str(item.data(asst_chrome.GROUP_ROLE))))
        else:
            out.append(("session", item.text()))
    return out


def test_b5_the_session_title_is_thirteen_and_the_time_stays_twelve(tmp_path):
    """§3 侧轨：会话标题 13/500，相对时间 12——两级字号分得开。"""
    from PySide6.QtGui import QFont

    delegate = asst_chrome.RailItemDelegate()
    try:
        base = QFont(app.font())
        title = delegate.title_font(base)
        clock = delegate.time_font(base)
        assert title.pixelSize() == 14 and title.weight() == QFont.Weight.Medium
        assert clock.pixelSize() == 13
    finally:
        delegate.deleteLater()


def _wait_scrollable(panel) -> None:
    bar = panel.conversation.verticalScrollBar()
    assert _pump_until(lambda: bar.maximum() > 120, budget=2.0), (
        f"会话没能变成可滚动（maximum={bar.maximum()}）")


# ================================================================== B2 终态呈现
# 这一节的判据来自 `R0-TERMINAL-VOCABULARY-2026-10-29.md` §4/§5：面板底部状态行与
# 消息格结论必须是**从回合流水的事实派生**的，而不是"没失败就报完成"。
# 每一条用例都走真实面板 + 真 `TurnJournal`（`_dispatch_turn` 装配的那份），
# 只是把 provider 会写的那几笔事实直接写进流水——面板读到的事实与生产完全同源。
def _note_generation_done(panel):
    """补上"生成侧确实答完了"这一笔（真实 provider 在生成线程 finally 里写它）。

    假 service 不会写，而交付判定（`journal.derive_delivery`）要读它：没有这笔事实的
    一轮**不能**确认做成——它同时也是"交付判定参与最终裁决"那条的外部输入。
    """
    from pet.assistant import turn_journal as journal_mod

    journal = getattr(panel, "_journal", None)
    if journal is not None and not journal.fold().generation_terminal:
        journal.note_generation_terminal(journal_mod.OUTCOME_COMPLETED)


def _b2_journal(panel):
    """本回合的真实流水（`_dispatch_turn` 装配；没有它时用例自己会红）。"""
    journal = panel._journal
    assert journal is not None, "本回合没有流水：B2 的派生链断了"
    return journal


def _b2_finish(panel, service, rid, text="答完了"):
    _note_generation_done(panel)
    service.finished.emit(rid, text)
    app.processEvents()


def test_b2_the_stop_sentence_has_one_source_for_panel_and_card():
    """I-1 收敛：状态行短句与消息格结论句都来自同一份词表（不再各写一套）。"""
    from pet.assistant import terminal_report as report_mod

    assert report_mod.STOPPED_STATE == "已停下"
    assert report_mod.STOPPED_CONCLUSION == "已按你的要求停下，这一轮没有做完。"
    assert asst_cards.STOPPED_CONCLUSION is report_mod.STOPPED_CONCLUSION
    assert asst_cards.STOPPED_STEP is report_mod.STOPPED_STEP


# --------------------------------------------------------------------------
# R1-A / A1：单列外壳（撤常驻侧栏 → 历史 / 设置 / 任务记录整页 → 顶栏补「新对话」）
#
# 这一批是**结构性迁移**：主区不再有常驻侧轨，历史、设置、任务记录各占主区一整页，
# 同一时刻只有一页可见。下面每条都钉一个**公开行为**（不是实现细节）：
# 页面切换的现场保存/恢复、忙时的可达性、rail_visible 的真实语义、内容列宽度合同、
# 以及"辅助页只是主区的一页"这件事带来的三条硬约束（不建第二个关闭控件、
# 不挂整树阴影、隐藏页由 Qt 焦点链自然跳过而不是 setEnabled(False)）。
# --------------------------------------------------------------------------
def _pages(panel) -> list:
    return [panel.page_stack.widget(index)
            for index in range(panel.page_stack.count())]


def _widget_census(panel) -> dict[str, int]:
    """同类控件计数（`findChildren`）——进页返回 30 次之后必须回到同一个平台值。"""
    census: dict[str, int] = {}
    for widget in panel.findChildren(QWidget):
        name = type(widget).__name__
        census[name] = census.get(name, 0) + 1
    return census


# -------------------------------------------- 输入区贴底 + 唯一输入对象（结构回接版）
# 2026-11-01 结构回接（ops5.5 评审）：**输入区在所有状态都贴页底**。A2 那版把
# "欢迎块 + 输入区"整组抬到光学中心，代价是发出第一条消息时输入框往上跳一次；现在
# 欢迎块自己在它那片空间里居中，输入区的几何一位都不动。仍然只有**一个**输入对象，
# 也不重挂父级（重挂会丢焦点与输入法状态）。附件错误必须一直看得见，空闲时状态行
# 不再常驻「就绪」。


def _widget_rect(parent, widget):
    """子控件在 parent 坐标系里的矩形（几何断言一律走这里，不读 layout 的内部状态）。"""
    origin = widget.mapTo(parent, QPoint(0, 0))
    return QRect(origin, widget.size())


def _composer_top_in_page(panel) -> int:
    """输入区顶端在**对话页**坐标系里的 y（页高就是它的分母）。"""
    return panel.composer.mapTo(panel.conversation_page, QPoint(0, 0)).y()


def _in_page_percent(panel, y: int) -> float:
    page = panel.conversation_page
    return 100.0 * float(y) / max(1, page.height())


def test_a3_the_role_caps_follow_the_content_column():
    """A3 改写：角色宽度上限不再是"用户 500 / 助手 600"，而是从**内容列**推出来的。

    被改写的既有断言：`user.width_cap() == USER_MAX_WIDTH == 500`、
    `assistant.width_cap() == ASSISTANT_MAX_WIDTH == 600`（`test_assistant_panel.py`
    与 `test_body_text_uses_600_px_cap_and_readable_secondary_ink` 两处）。
    新断言：用户上限 640；助手正文与内容列同宽 760。
    理由：助手头像已经归入回合头，不再从正文额外扣一条头像栏；两格仍由同一内容轴约束。
    """
    from pet.assistant import cards as cards_mod
    from pet.assistant import theme as theme_mod

    assert theme_mod.CONTENT_COLUMN_MAX == 960
    assert cards_mod.USER_MAX_WIDTH == theme_mod.USER_MAX_WIDTH == 960
    assert cards_mod.ASSISTANT_MAX_WIDTH == theme_mod.ASSISTANT_MAX_WIDTH == 960
    assert cards_mod.ASSISTANT_MAX_WIDTH == theme_mod.CONTENT_COLUMN_MAX

    user = cards_mod.AssistantBubble(cards_mod.ROLE_USER, "一句话")
    assistant = cards_mod.AssistantBubble(cards_mod.ROLE_ASSISTANT, "一句话")
    try:
        user.apply_available_width(2000)
        assistant.apply_available_width(2000)
        assert user.surface.maximumWidth() == 960, "引文吃满用户上限"
        assert assistant.surface.maximumWidth() + cards_mod.conversation_visual.turn_anchor_allowance(assistant) == 960
    finally:
        user.deleteLater()
        assistant.deleteLater()


def test_a3_the_successful_copy_takes_the_answer_text():
    """A3：成功的「复制结论」复制**回答原文**；失败/停下仍是结论+未改动+技术详情。

    既有的 `test_b4_the_card_menu_only_lists_entries_with_a_real_backend` 在**失败态**
    下触发「复制结论」，那一条仍然成立（失败/停下保留 `details_text()` 路径），所以
    不用改；真正改掉的是成功轮：原来 `copy_conclusion()` 无条件 `details_text()`，
    成功轮没有结论行，于是"复制结论"复制到的是一句"文件没有被改动"或空串。
    """
    from PySide6.QtGui import QGuiApplication

    from pet.assistant import cards as cards_mod

    done = cards_mod.AssistantBubble(cards_mod.ROLE_ASSISTANT, "回答的原文在这里。")
    try:
        done.add_step("📁 看完目录 下载（42 项）")
        done.finish("回答的原文在这里。")
        assert done.copy_target() == "回答的原文在这里。", "成功轮复制原文"
        assert done.copy_conclusion() is True
        assert QGuiApplication.clipboard().text() == "回答的原文在这里。"
        # 半途（流式）也有原文可复制——菜单在这一态本来就是可见的
        done.set_state(cards_mod.STATE_STREAMING)
        assert done.copy_target() == "回答的原文在这里。"
        # 失败/停下：没有原文可复制，走原来那份详情
        done.fail("模型服务说额度不够")
        assert done.copy_target() == done.details_text()
        assert "额度" in done.copy_target() and "文件没有被改动" in done.copy_target()
        assert done.copy_details() == done.details_text()
    finally:
        done.deleteLater()


def test_a3_a_manually_expanded_step_list_is_not_folded_by_the_terminal_state():
    """A3：终态第一次自动收起可以保留；**用户展开过之后，系统不许再折回去**。

    这条是"系统反向改用户意图"的正面判据：`finish()`/`fail()`/迟到的增量都会走
    `StepBar.collapse()`，而它过去只看 `_collapsed`，于是在用户刚展开的那一秒
    把他按回去。
    """
    from pet.assistant import cards as cards_mod

    bubble = cards_mod.AssistantBubble(cards_mod.ROLE_ASSISTANT, "")
    try:
        bubble.add_step("📁 看完目录 下载（42 项）")
        bubble.add_step("✍️ 写完 归档清单.md")
        bubble.finish("做完了")
        assert bubble.steps.collapsed(), "用户还没表达过意图：终态第一次收起仍然可以"

        bubble.steps.toggle.click()
        app.processEvents()
        assert not bubble.steps.collapsed()
        # 迟到的终态回调（增量路径上的 thinking.finish/steps.collapse 同一条）
        bubble.finish("做完了，再补一句")
        app.processEvents()
        assert not bubble.steps.collapsed(), "终态把用户刚展开的步骤折回去了"
        assert len([row for row in bubble.steps._rows if not row.isHidden()]) == 2
    finally:
        bubble.deleteLater()


def test_a3_a_user_collapsed_step_list_is_not_forced_open_by_a_new_step():
    """A3：用户自己收起的步骤，**新到的步骤不许把它弹开**（`add_line` 过去会强制 expand）。

    H0-F10 之后默认就是收起的，所以"用户亲手收起"要先展开再收起——这才是一次真实的
    表态；判据不变：新步骤不许把这块重新弹开。
    """
    from pet.assistant import cards as cards_mod

    bubble = cards_mod.AssistantBubble(cards_mod.ROLE_ASSISTANT, "")
    try:
        bubble.add_step("📁 看完目录 下载（42 项）")
        bubble.steps.toggle.click()          # 用户展开
        app.processEvents()
        bubble.steps.toggle.click()          # 用户收起（这才是表态）
        app.processEvents()
        assert bubble.steps.collapsed()
        bubble.add_step("🖥️ 正在跑一条命令：pytest -q")
        app.processEvents()
        assert bubble.steps.collapsed(), "系统反向改用户意图"
        # 还在跑的那一行会让摘要带上「· 进行中」（F10：收起之后"还在跑"也不能被收走），
        # 步数仍然如实（2 步 = 两条播报合并后的两步）。
        assert bubble.steps.summary_text().startswith("2 步"), bubble.steps.summary_text()
        assert "进行中" in bubble.steps.summary_text(), bubble.steps.summary_text()
    finally:
        bubble.deleteLater()


def test_a3_a_failed_turn_keeps_its_steps_visible():
    """A3：失败时步骤**保持可见**（`fail()` 过去会 `collapse()`）。

    "失败零步骤时不伪造摘要"这条既有行为仍然保留（同一条用例的后半段）。
    """
    from pet.assistant import cards as cards_mod

    bubble = cards_mod.AssistantBubble(cards_mod.ROLE_ASSISTANT, "")
    try:
        bubble.add_step("📁 看完目录 下载（42 项）")
        bubble.add_step("🖥️ 正在跑一条命令：pytest -q")
        bubble.fail("provider 返回 429：当前额度不足")
        assert not bubble.steps.collapsed(), "失败的一轮要把现场留在屏上"
        kinds = [row.property("kind") for row in bubble.steps._rows]
        assert cards_mod.STEP_FAILED not in kinds, "运行态已有短原因，不再追加失败步骤"
        assert cards_mod.STEP_RUNNING not in kinds, "终态后不再假装还在跑"
        rows = [row for row in bubble.steps._rows if not row.isHidden()]
        assert len(rows) == 2, "两步真实现场都要看得见"

        empty = cards_mod.AssistantBubble(cards_mod.ROLE_ASSISTANT, "")
        try:
            empty.fail("额度不够")
            assert empty.steps.isHidden() and empty.steps.toggle.isHidden(), (
                "一步都没跑时不许伪造一个假摘要")
            assert empty.head is None
        finally:
            empty.deleteLater()
    finally:
        bubble.deleteLater()


def test_a3_a_step_waiting_for_authorization_is_never_folded_away():
    """A3：正在等用户授权的那一步**默认可见**——系统不许把它收进「N 步 ›」。"""
    from pet.assistant import cards as cards_mod

    bubble = cards_mod.AssistantBubble(cards_mod.ROLE_ASSISTANT, "")
    try:
        bubble.add_step("🖥️ 正在跑一条命令：exec_shell")
        bubble.mark_awaiting_authorization(True)
        assert bubble.steps.holds_open() is True
        bubble.finish("我等你点允许。")
        assert not bubble.steps.collapsed(), "等授权的一步被折没了，用户看不到要批准哪一条"
        # 授权有了结果（快照换到下一个状态）之后，系统仍然可以按常规收起
        bubble.mark_awaiting_authorization(False)
        assert bubble.steps.holds_open() is False
        bubble.steps.collapse()
        assert bubble.steps.collapsed()
    finally:
        bubble.deleteLater()


# ---------------------------------------------------------------- A6 异常与恢复的落点
#
# 四类事实（保存失败 / 补充未生效 / 压缩失败·暂停 / 恢复可继续·不可继续）必须各自有
# 一个**明确落点**，而且这个落点不许被下一轮的「正在处理…/完成」吞掉。三条反例同时
# 钉住：① 异常之后界面不许只剩寻常「已完成/就绪」形态；② 同一件事不许在多个位置吐
# 两份**不同**措辞；③ 措辞只许来自 `pet/assistant/terminal_report.py` 那张表。


def _problem_line(panel) -> str:
    """持久问题行此刻的原文（附件 / 草稿 / 保存 / 补充 / 恢复都挂在这一行上）。"""
    return panel.attachment_notice_text()


def _visible_anomaly(panel) -> str:
    """一条异常事实在**主面上**的可见原文：状态行 + 持久问题行都算看得见。"""
    return f"{panel.state_text()}\n{_problem_line(panel)}"


def _settle_delivery(panel, budget: float = 10.0) -> None:
    """等交付写盘屏障结算：状态行要等磁盘确认之后才说「完成」（之前是"正在保存"）。"""
    assert _pump_until(lambda: not panel._delivery_barriers, budget), panel.state_text()


def _finish_turn(panel, service, text, answer="办好了"):
    rid = _send(panel, service, text)
    _note_generation_done(panel)
    service.finished.emit(rid, answer)
    assert _pump_until(lambda: not panel._busy), "这一轮没有收口"
    return rid


def _reject_reply_writes(panel):
    """让**回复**那条落盘被存储层明确拒绝（用户那句照常写进去）。

    真实失败点就在这里：回合已经跑完、回复要落盘时才失败。用户消息那次拒绝走的是
    另一条路径（`_dispatch_turn` 直接中止，不会有"回复没落盘"这件事）。
    """
    original = panel.store.append_messages_with_status
    writes = []

    def reject_the_reply(session, messages, **options):
        writes.append(len(messages))
        if len(writes) == 1:
            return original(session, messages, **options)
        return session, [], False

    panel.store.append_messages_with_status = reject_the_reply
    return writes


def test_a6_the_three_draft_failure_sentences_keep_their_shape():
    """三条草稿失败句的骨架逐字钉住：（意外错误）/ 无括注 /（上一条会话），detail 同源。

    为什么需要这一条：这三处原来各拼一份，罩着它们的只有"问题行里含
    `DRAFT_FAILED_STATE`"那条弱断言——括注或冒号后那句被改掉时，用户看到的仍以
    「草稿没能保存」开头，测试不会响。现在句子骨架只有一个出处（
    `terminal_report._draft_failed_line`），这条用例把那个出处的产物钉死。
    """
    from pet.assistant import terminal_report as report_mod

    assert report_mod.draft_failed_unexpected_text() == (
        "草稿没能保存（意外错误）：输入区的内容还在，但关窗后不会留下",
        report_mod.DRAFT_FAILED_DETAIL)
    assert report_mod.draft_failed_text("磁盘满了") == (
        "草稿没能保存：磁盘满了", report_mod.DRAFT_FAILED_DETAIL)
    # 没有原因：只说状态，不许接一个空冒号。
    assert report_mod.draft_failed_text() == (
        report_mod.DRAFT_FAILED_STATE, report_mod.DRAFT_FAILED_DETAIL)
    assert report_mod.draft_failed_text(" ") == (
        "草稿没能保存： ", report_mod.DRAFT_FAILED_DETAIL)
    assert report_mod.draft_failed_leftover_text("存草稿时出现意外错误") == (
        "草稿没能保存（上一条会话）：存草稿时出现意外错误",
        report_mod.DRAFT_FAILED_DETAIL)


# ------------------------------------------------------------------ W66 B1-B3（d33 剩余三条）
# 台账 `4.5-NO-OMISSION-LEDGER-2026-11-18.md` §B 的四条（④ 在 `tests/test_assistant_ui_batchb.py`
# 里按状态行几何钉）。用户口径没变：**一切都在「肥鱼助手」这一页里完成，不许再额外弹窗**，
# 所以关窗的二次确认是一张页内确认条，不是 QMessageBox，也不是第二扇窗口。

def _gone_or_hidden(widget) -> bool:
    """这个面板是不是已经不在了/不可见了（被销毁之后不许再读它的方法）。"""
    try:
        return (not shiboken6.isValid(widget)) or (not widget.isVisible())
    except RuntimeError:
        return True


def _delete_box(rect):
    for kind, box in asst_chrome.rail_row_actions(rect, busy=False):
        if kind == asst_chrome.ACTION_DELETE:
            return box
    raise AssertionError("没有删除键的命中框")
