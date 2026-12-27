"""K3.2 恢复版工作台（`pet.assistant.k32_ui`）纯映射与纯视图回归测试。

默认走 offscreen；不启动 Harness 子进程、不访问网络模型、不写系统钥匙串。
"""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest
import shiboken6
from PySide6.QtWidgets import QApplication

from pet.assistant import task_tree as tt
from pet.assistant.k32_ui import presentation as pres
from pet.assistant.k32_ui.backend import draft_store_for
from pet.assistant.k32_ui.side_question import SideQuestionResult, clean_side_error
from pet.config import Config


@pytest.fixture(scope="module")
def app():
    inst = QApplication.instance()
    if inst is None:
        inst = QApplication([])
    return inst


def _tool(name: str, target: str = "", summary: str = "", outcome: str = "", state: str = "started"):
    return SimpleNamespace(
        operation_id="op-1",
        tool_name=name,
        target=target,
        summary=summary,
        outcome=outcome,
        state=state,
        exit_code=None,
        truncated=False,
        error_text="失败原因" if outcome == "failed" else "",
        output_ref={},
    )


def test_task_tools_never_surface_raw_tool_name_or_identity():
    row = _tool("task.spawn", "task.spawn:session:deadbeef123456/branch:main")
    assert pres.is_internal_task_tool("task.spawn") is True
    assert pres.clean_target_text(row.target, "D:/ws") == ""
    spec = pres.tool_trace_spec(row, workspace="D:/ws")
    assert spec["verb"] == "派出子任务"
    assert spec["target"] == "" and "task.spawn" not in spec["verb"]


def test_workspace_paths_are_relative_and_temp_roots_removed():
    ws = "D:/work/proj"
    assert pres.clean_target_text("D:/work/proj/src/a.py", ws) == "src/a.py"
    outside = "C:/Users/me/AppData/Local/Temp/tmpXYZ/note.txt"
    shown = pres.clean_target_text(outside, ws)
    assert shown == "note.txt"
    assert "Temp" not in shown and "Users" not in shown
    detail = pres.clean_detail_text(f"{ws}/src/a.py", ws)
    assert ws not in detail and "src/a.py" in detail


def test_unknown_namespaced_tool_does_not_render_machine_tool_name():
    row = _tool("task.unknown_internal", "")
    spec = pres.tool_trace_spec(row, workspace="D:/ws")
    assert "task." not in spec["verb"]


def test_fish_row_view_uses_production_status_text_and_no_fake_model_or_progress():
    child = tt.ChildRow(task_id="task:123-9", status="committed", model_id="", role_name="核查分支",
                        wall_clock_ms=26000, order=1)
    view = pres.fish_row_view(child, 1)
    assert view["meta_text"] == "已交付 · 26s"
    assert view["model"] == "" and view["state"] == "done"
    assert "task:" not in view["task"] and "task:" not in view["action"]
    running = pres.fish_row_view(tt.ChildRow(task_id="task:123-10", status="running", cancel_requested=True), 0)
    assert running["stoppable"] is False
    assert "尚未证明已停" in running["action"]

def test_fish_row_uses_spawn_objective_and_filters_machine_phase_note():
    child = tt.ChildRow(task_id="task:1-1", status="running", order=0,
                        progress_note="model", operations=("op-1",))
    tools = (
        SimpleNamespace(operation_id="op-other", tool_name="task.spawn",
                        target="task.spawn:session:s1/branch:main",
                        arguments_preview='{"task":"别的任务"}'),
        SimpleNamespace(operation_id="op-1", tool_name="task.spawn",
                        target="task.spawn:session:s1/branch:main",
                        arguments_preview='{"task":"核对连接配置的读写边界"}'),
    )
    obj = pres.child_objective_from_tools(tools, child)
    assert obj == "核对连接配置的读写边界"
    view = pres.fish_row_view(child, 0, objective=obj)
    assert view["task"] == "核对连接配置的读写边界"
    assert "model" not in view["task"] and view["action"] != "model"
    bare = pres.fish_row_view(child, 0)
    assert bare["task"] != "model" and bare["action"] != "model"
    progressing = pres.fish_row_view(
        tt.ChildRow(task_id="task:1-2", status="running", order=0, progress_note="正在读取连接配置"), 0,
        objective=obj)
    assert progressing["task"] == "核对连接配置的读写边界"
    assert progressing["action"] == "正在读取连接配置"
    by_summary = tt.ChildRow(task_id="task:1-9", status="running", order=2)
    summary_tools = (
        SimpleNamespace(operation_id="op-a", tool_name="task.spawn", summary="child task:1-9 is spawned (4 request(s) reserved)",
                        target="task.spawn:session:s1", arguments_preview='{"task":"精确按摘要匹配的任务"}'),
    )
    assert pres.child_objective_from_tools(summary_tools, by_summary, 0) == "精确按摘要匹配的任务"
    orphan = tt.ChildRow(task_id="task:1-3", status="running", order=1,
                         note="本成员自己的回报原话")
    tools2 = tools + (SimpleNamespace(
        operation_id="op-2", tool_name="task.spawn",
        target="task.spawn:session:s1/branch:main", summary="child task:1-4 is spawned",
        arguments_preview='{"task":"检查窄窗口焦点与键盘路径","long":"' + "x" * 600),)
    # 禁止按位置兜底：无精确对应关系时不得拿别的 task.spawn 原话贴到本成员头上
    assert pres.child_objective_from_tools(tools2, orphan) == ""
    view_orphan = pres.fish_row_view(orphan, 0, objective=pres.child_objective_from_tools(tools2, orphan))
    assert view_orphan["task"] == "本成员自己的回报原话"
    # 原测试前两处 positional index 调用也同步去掉
    assert "核对连接配置的读写边界" in pres.child_objective_from_tools(tools, child)



def test_terminal_status_honesty_for_unverified_delivery():
    assert pres.terminal_status_text("delivered_unverified") == ""
    assert pres.terminal_status_text("completed", verification_status="unverified") == ""
    assert pres.terminal_status_text("cancelled") == "已取消"
    assert pres.terminal_status_text("failed") == "未完成"


def test_k32_turn_block_never_shows_forbidden_verification_labels(app):
    from pet.assistant import terminal_report
    from pet.assistant.k32_ui import backend as k32_backend
    from pet.assistant.k32_ui.turn_block import TurnBlock

    forbidden = ("未独立核验", "本轮没有独立核验", "缺少独立判据", "VerifySpec", "请以你的实际复核为准")
    sources = list(k32_backend.TERMINAL_STATUS_FALLBACK.values()) + [terminal_report.DELIVERED_UNVERIFIED_DETAIL]
    for state in ("completed", "delivered_unverified", "failed", "cancelled", "budget_exhausted"):
        for ver in ("", "unverified", "verified"):
            sources.append(pres.terminal_status_text(state, "已答复。", ver))
    for text in sources:
        for bad in forbidden:
            assert bad not in text, (bad, text)

    tb = TurnBlock("整理一下", "model", running=False)
    assert tb.status_label.isHidden()

    view = SimpleNamespace(
        terminal_state="delivered_unverified", verification_status="unverified",
        summary="已答复。", summary_kind="delivered_unverified",
        answer_text="这是整理好的结果。", tools=(), tools_total=0,
    )
    tb.apply_view(view)
    assert tb.status_label.isHidden() and tb.status_label.text() == ""
    assert "这是整理好的结果" in tb._last_body

    view2 = SimpleNamespace(**{**vars(view), "terminal_state": "completed"})
    tb.apply_view(view2)
    assert tb.status_label.isHidden()

    view3 = SimpleNamespace(**{**vars(view), "terminal_state": "failed"})
    tb.apply_view(view3)
    assert not tb.status_label.isHidden() and tb.status_label.text() == "未完成"
    tb.deleteLater()


def test_draft_store_key_is_windows_filename_safe(tmp_path):
    cfg = Config(base=tmp_path / "cfg")
    sid = "session:897c3bf17e562e14fb6a7474"
    store = draft_store_for(cfg, sid)
    assert ":" not in store.path.name
    w = store.write("保留的草稿", cursor_pos=3)
    assert w.ok is True, w.reason
    r = store.read()
    assert r.draft is not None and r.draft.text == "保留的草稿"


def test_side_result_from_mapping_dedupes_by_question_and_error_humanized(app):
    base = {
        "sideQuestionId": "side:1", "status": "completed", "question": "同一问", "answer": "旧答案",
        "history": [{"question": "第一问", "answer": "第一答", "status": "completed"},
                    {"question": "同一问", "answer": "旧答案", "status": "completed"}],
    }
    r = SideQuestionResult.from_value(base)
    from pet.assistant.k32_ui.side_question import SideQuestionPanel

    panel = SideQuestionPanel()
    panel.apply_result(r)
    updated = dict(base, answer="更新后的同轮答案")
    panel.apply_result(updated)
    assert len(panel.turn_views) == 2
    assert panel.turn_views[-1].answer == "更新后的同轮答案"
    shiboken6.delete(panel)
    assert "method_not_found" not in clean_side_error("[-32601 method_not_found] unknown method session.sideConversation")
    assert clean_side_error("[-32000 timeout] 上游超时") == "上游超时"


def test_approval_mapping_never_exposes_temp_path_in_main_lines():
    ws = "C:/work/ws"
    p = SimpleNamespace(
        request_id="req-internal-1", summary=f"fs.write: fs.write on {ws}/sub/note.txt",
        child_task="", options=("allow", "deny"),
        raw={"toolName": "fs.write", "arguments": {"path": f"{ws}/sub/note.txt", "content": "v2"}},
    )
    view = pres.describe_approval(p, workspace=ws)
    assert view["title"] == "允许写文件「note.txt」吗？"
    assert ws not in view["title"] and ws not in view["action_desc"]
    assert view["action_desc"] == "写文件  ·  sub/note.txt"


def test_clickframe_keyboard_focus_draws_without_geometry_change(app):
    from pet.assistant.k32_ui.widgets import ClickFrame

    w = ClickFrame()
    w.resize(160, 40)
    w.show()
    w.setFocus(__import__("PySide6.QtCore", fromlist=["Qt"]).Qt.FocusReason.TabFocusReason)
    assert w.width() == 160 and w.height() == 40
    shiboken6.delete(w)


def test_shell_shadow_pixmap_dpr_center_and_soft_margin(app):
    from PySide6.QtCore import QSize

    from pet.assistant.k32_ui.window_shell import build_shell_shadow_pixmap

    pm = build_shell_shadow_pixmap(QSize(400, 300), ratio=1.5)
    assert abs(pm.devicePixelRatio() - 1.5) < 1e-6
    img = pm.toImage()
    assert img.width() == 636 and img.height() == 486
    cx, cy = img.width() // 2, img.height() // 2
    assert img.pixelColor(cx, cy).alpha() == 255
    assert img.pixelColor(1, 1).alpha() < 30
    pad = round(12 * 1.5)
    mid_y = cy
    margin_alphas = [img.pixelColor(x, mid_y).alpha() for x in range(0, pad, 2)]
    assert max(margin_alphas) > 5
    assert margin_alphas[-1] >= margin_alphas[0]


def test_fish_school_last_in_list_flag_follows_membership(app):
    from pet.assistant.k32_ui.widgets import FishMemberRow, FishSchoolWidget

    def row(mid):
        return FishMemberRow(mid, f"任务 {mid}", "核对", "running", 10, "", "", member_id=mid)

    fish = FishSchoolWidget()
    try:
        fish.set_members([row("a"), row("b"), row("c")])
        assert [bool(r.property("lastInList")) for r in fish.members] == [False, False, True]
        fish.upsert_members([row("b"), row("c"), row("d")])
        assert [m.member_id for m in fish.members] == ["b", "c", "d"]
        assert [bool(r.property("lastInList")) for r in fish.members] == [False, False, True]
        fish.upsert_rows([("x", lambda _old: row("x"))])
        assert [bool(r.property("lastInList")) for r in fish.members] == [True]
        assert fish.members[0].property("lastInList") is True
    finally:
        shiboken6.delete(fish)


def test_whale_avatar_crossfade_box_and_reduced_motion_settles(app):
    import inspect

    from pet.assistant.k32_ui.identity import WhaleAvatar

    src = inspect.getsource(WhaleAvatar.paintEvent)
    assert "adjusted(-2" not in src

    av = WhaleAvatar("idle", size=34)
    try:
        av.set_state("working")
        assert av._old_pix is not None and av._blend < 1.0
        av.set_reduced_motion(True)
        assert av._blend == 1.0 and av._old_pix is None and not av._timer.isActive()
        av.set_reduced_motion(False)
        av.set_state("done")
        assert av._timer.isActive() and av._old_pix is not None
        av.set_reduced_motion(True)
        assert av._blend == 1.0 and av._old_pix is None and not av._timer.isActive()
    finally:
        shiboken6.delete(av)


def test_library_close_focus_restore_and_prewarm_guard_without_engine(app, tmp_path):
    from PySide6.QtCore import QEventLoop, QTimer

    from pet.assistant import harness_session as hsm
    from pet.assistant.k32_ui.panel import K32RecoveredPanel

    def pump(ms):
        loop = QEventLoop()
        QTimer.singleShot(ms, loop.quit)
        loop.exec()

    cfg = Config(base=tmp_path / "cfg")
    cfg.set("assistant_harness_engine", hsm.ENGINE_OFF)
    cfg.set("chat_agent_write_root", str(tmp_path))
    cfg.save()
    win = K32RecoveredPanel(cfg, workspace=str(tmp_path))
    try:
        win.show()
        pump(80)
        win.open_library()
        pump(40)
        win.session_library.close_library()
        pump(20)
        win._restore_library_focus()
        assert win.composer.edit is not None

        win.controller._ready = True
        assert win.controller._assistant is None or not win.controller._assistant.available()
        assert win.settings_page.prewarm() is False
        assert win.settings_page._built is False
        assert win._try_idle_prewarm_settings() is None
        assert win.settings_page._built is False
    finally:
        win._close_confirmed = True
        win.close()
        pump(80)


def _pump_qt(app, ms):
    from PySide6.QtCore import QEventLoop, QTimer
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def _pump_until_qt(app, cond, timeout_s=8.0):
    import time
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        app.processEvents()
        try:
            if cond():
                return True
        except Exception:
            pass
        _pump_qt(app, 25)
    app.processEvents()
    return bool(cond())


def test_permission_set_execution_tier_pairs_approval_and_mirrors_launch_keys(app, tmp_path, monkeypatch):
    from PySide6.QtCore import QObject

    from pet.assistant import harness_config as hc
    from pet.assistant.k32_ui.backend import K32BackendController

    cfg = Config(base=tmp_path / "cfg")
    cfg.set("assistant_harness_exec_tier", "workspace")
    cfg.set("assistant_harness_approval", "ask")
    cfg.save()

    calls = []

    class FakeLink(QObject):
        def __init__(self, *args, **kwargs):
            super().__init__()

        def set_mode(self, tier, approval, session_id=None):
            calls.append((tier, approval))
            return hc.ModeWrite(
                committed=True, source=hc.SOURCE_PATCH, tier=tier, approval=approval,
                workspace_key=str(tmp_path), revision=2, activation="applied",
            )

    monkeypatch.setattr(hc, "HarnessConfigLink", FakeLink)
    monkeypatch.setattr(K32BackendController, "ensure_ready", lambda self: None)
    ctrl = K32BackendController(cfg)
    fake_assistant = SimpleNamespace(apply_capability_policy=lambda: None)
    monkeypatch.setattr(ctrl, "_ensure_assistant_sync", lambda: fake_assistant)
    monkeypatch.setattr(ctrl, "live_client", lambda: object())

    tiers_emitted = []
    notices = []
    ctrl.execTierChanged.connect(tiers_emitted.append)
    ctrl.stateNotice.connect(lambda text, warn: notices.append((text, warn)))

    try:
        ctrl.set_execution_tier("host-auto")
        assert _pump_until_qt(app, lambda: bool(tiers_emitted))
        disk_cfg = Config(base=tmp_path / "cfg")
        assert calls == [("host-auto", "allow")], calls
        assert cfg.get("assistant_harness_exec_tier") == "host-auto"
        assert cfg.get("assistant_harness_approval") == "allow"
        assert disk_cfg.get("assistant_harness_approval") == "allow"
        assert tiers_emitted == ["host-auto"]
    finally:
        ctrl.close_backend()


def test_permission_widening_from_header_asks_inline_confirm_safe_cancel_and_confirm(app, tmp_path, monkeypatch):
    from pet.assistant import harness_session as hsm
    from pet.assistant.k32_ui.panel import K32RecoveredPanel

    cfg = Config(base=tmp_path / "cfg")
    cfg.set("assistant_harness_engine", hsm.ENGINE_OFF)
    cfg.set("assistant_harness_exec_tier", "read-only")
    cfg.set("assistant_harness_approval", "ask")
    cfg.set("chat_agent_write_root", str(tmp_path))
    cfg.save()

    win = K32RecoveredPanel(cfg, workspace=str(tmp_path))
    calls = []
    monkeypatch.setattr(win.controller, "set_execution_tier", lambda tier: calls.append(tier))
    try:
        win.show()
        win.activateWindow()
        _pump_qt(app, 80)
        assert win.header.perm_btn.text() == "只读"

        win.header.permissionChosen.emit("workspace")
        _pump_qt(app, 60)
        assert not win.confirm_strip.isHidden(), "切到非只读档必须先摆出页内后果确认"
        assert calls == [], "确认前不能写任何设置"
        assert QApplication.focusWidget() is win.confirm_strip.cancel_btn

        win.confirm_strip.cancel_btn.click()
        _pump_qt(app, 40)
        assert calls == [] and win.confirm_strip.isHidden()
        assert win.header.perm_btn.text() == "只读"

        win.header.permissionChosen.emit("workspace")
        _pump_qt(app, 40)
        win.confirm_strip.confirm_btn.click()
        _pump_qt(app, 40)
        assert calls == ["workspace"]
    finally:
        win._close_confirmed = True
        win.close()
        _pump_qt(app, 80)


def test_backend_missing_model_refusal_skips_serve_launch_and_gives_clean_reason(app, tmp_path, monkeypatch):
    from pet.assistant import harness_session as hsm
    from pet.assistant.k32_ui.backend import K32BackendController

    cfg = Config(base=tmp_path / "cfg")
    cfg.set("assistant_harness_engine", hsm.ENGINE_STDIO)
    chat = dict(cfg.get("chat"))
    active = chat.get("active_provider")
    if active in (chat.get("providers") or {}):
        chat["providers"] = {active: {**chat["providers"][active], "base_url": "http://127.0.0.1:9", "api_key": ""}}
        cfg.set("chat", chat)
    cfg.set("assistant_harness_root", str(tmp_path / "store"))
    cfg.set("chat_agent_write_root", str(tmp_path))
    cfg.save()

    assistant = hsm.HarnessAssistant(cfg, workspace=str(tmp_path))
    monkeypatch.setattr(assistant, "submit_refusal", lambda: "没有可用的模型服务商：执行引擎需要服务商设置或显式的脚本 provider")
    client_calls = []
    monkeypatch.setattr(assistant, "client", lambda: client_calls.append(1) or (_ for _ in ()).throw(RuntimeError("client called")))
    monkeypatch.setattr(K32BackendController, "_ensure_assistant_sync", lambda self: assistant)
    ctrl = K32BackendController(cfg)
    ready_signals = []
    ctrl.readyChanged.connect(lambda ok, reason: ready_signals.append((ok, reason)))
    try:
        assert _pump_until_qt(app, lambda: bool(ready_signals), 10.0)
        ok, reason = ready_signals[0]
        assert ok is False
        assert client_calls == [], f"已知无模型服务商时不应拉起注定退出的 serve：{client_calls}"
        assert "模型服务商" in reason and "脚本" not in reason and "harness closed" not in reason.lower(), reason
    finally:
        monkeypatch.setattr(assistant, "close", lambda: None)
        ctrl.close_backend()


def test_panel_missing_model_ready_failure_and_send_show_friendly_guidance(app, tmp_path, monkeypatch):
    from pet.assistant import harness_session as hsm
    from pet.assistant.k32_ui.panel import K32RecoveredPanel

    cfg = Config(base=tmp_path / "cfg")
    cfg.set("assistant_harness_engine", hsm.ENGINE_OFF)
    cfg.set("chat_agent_write_root", str(tmp_path))
    cfg.save()
    win = K32RecoveredPanel(cfg, workspace=str(tmp_path))
    monkeypatch.setattr(win.controller, "ensure_ready", lambda: None)
    try:
        win.show()
        _pump_qt(app, 60)
        win._on_ready_changed(False, "连接执行引擎失败：the harness closed the connection: pet-harness")
        _pump_qt(app, 60)
        footer = " ".join(lab.text() for lab in win.sidebar.findChildren(__import__("PySide6.QtWidgets", fromlist=["QLabel"]).QLabel) if lab.isVisible())
        notice = win.state_text()
        assert "harness closed" not in footer and "harness closed" not in notice

        win.controller._ready = False
        win._last_ready_reason = "没有可用的模型服务商：执行引擎需要服务商设置或显式的脚本 provider；不会用测试脚本顶替"
        win.set_input_text("保留这句尚未发出的问题")
        win.on_send()
        _pump_qt(app, 40)
        assert win.input_text() == "保留这句尚未发出的问题"
        assert ("模型" in notice or "设置" in notice or "模型" in win.state_text())
        assert "请稍候再试" not in win.state_text(), win.state_text()
    finally:
        win._close_confirmed = True
        win.close()
        _pump_qt(app, 80)


def test_friendly_engine_reason_translates_raw_stdio_close_and_model_jargon():
    from pet.assistant.k32_ui import presentation as pres

    fn = getattr(pres, "friendly_engine_reason", None)
    assert callable(fn), "presentation.friendly_engine_reason 尚未提供"
    raw = fn("连接执行引擎失败：the harness closed the connection: pet-harness")
    assert "harness closed" not in raw.lower() and ("连接" in raw or "引擎" in raw)
    model_reason = fn("没有可用的模型服务商：执行引擎需要服务商设置或显式的脚本 provider；不会用测试脚本顶替")
    assert "模型服务商" in model_reason and "脚本" not in model_reason and "设置" in model_reason
    ctx_reason = fn('连接执行引擎失败：the harness closed the connection: pet-harness: the context window of model "deepseek-v4-flash" is not declared (contextWindow). A window is a fact')
    assert "上下文窗口" in ctx_reason and "deepseek-v4-flash" in ctx_reason and "harness closed" not in ctx_reason and "A window" not in ctx_reason


def test_turn_started_does_not_yank_user_who_scrolled_up_while_preparing(app, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QWidget

    from pet.assistant import harness_session as hsm
    from pet.assistant.k32_ui.panel import K32RecoveredPanel

    cfg = Config(base=tmp_path / "cfg")
    cfg.set("assistant_harness_engine", hsm.ENGINE_OFF)
    cfg.set("chat_agent_write_root", str(tmp_path))
    cfg.save()
    win = K32RecoveredPanel(cfg, workspace=str(tmp_path))
    try:
        win.show()
        _pump_qt(app, 80)
        for i in range(12):
            filler = QWidget(win.scroll_content)
            filler.setMinimumHeight(120)
            win.insert_item(filler)
        pump_layout = win.scroll.widget().layout()
        if pump_layout is not None:
            pump_layout.activate()
        _pump_qt(app, 80)
        bar = win.scroll.verticalScrollBar()
        win._set_scroll_value(0)
        win._follow_output = False
        _pump_qt(app, 30)

        # Late turnStarted arriving after user already scrolled up during context prep
        win._on_turn_started(win.current_session_id(), object(), "用户刚发但还在准备上下文的回合", "test-model")
        _pump_qt(app, 120)
        assert win._follow_output is False
        assert bar.value() < 80, (bar.value(), bar.maximum())
    finally:
        win._close_confirmed = True
        win.close()
        _pump_qt(app, 80)


def test_turn_fault_finishes_running_block_and_shows_chinese_notice(app, tmp_path):
    from pet.assistant import harness_session as hsm
    from pet.assistant.k32_ui.backend import TurnMeta
    from pet.assistant.k32_ui.panel import K32RecoveredPanel

    cfg = Config(base=tmp_path / "cfg")
    cfg.set("assistant_harness_engine", hsm.ENGINE_OFF)
    cfg.set("chat_agent_write_root", str(tmp_path))
    cfg.save()
    win = K32RecoveredPanel(cfg, workspace=str(tmp_path))
    turn = type("FakeTurnHandle", (), {"harness_turn_id": "turn:crash-unit-1", "close": lambda self: None})()
    tb = win._make_turn_block("崩溃测试回合", "test-model", True)
    tb.set_status("正在写回答", running=True)
    win.insert_item(tb)
    win._turn_blocks[turn] = tb
    win._turn_order.append(turn)
    try:
        win.show()
        _pump_qt(app, 60)
        win.controller._active_turn = turn
        win.controller._turn_metas[turn] = TurnMeta(turn, win.current_session_id(), "崩溃测试回合", "test-model", running=True)
        win.controller._on_turn_fault(turn, SimpleNamespace(error="the harness closed the connection: pet-harness: read reset"))
        _pump_qt(app, 120)
        assert not win.controller.is_busy()
        assert tb.status_label.text() in ("未完成", "连接中断，未完成"), tb.status_label.text()
        assert tb._running is False
        notice = win.state_text()
        assert "the harness closed" not in notice.lower() and any(k in notice for k in ("中断", "未完成", "连接", "失败")), notice
    finally:
        win._close_confirmed = True
        win.close()
        _pump_qt(app, 80)


def test_friendly_engine_reason_does_not_confuse_info_stderr_for_missing_window():
    from pet.assistant.k32_ui import presentation as pres

    raw = ('the harness closed the connection: pet-harness: read reset '
           'stderr_tail=pet-harness: scripted model test-model: contextWindow 131072 (declared by provider model metadata), '
           'maxOutputTokens 8192 (declared by provider model metadata)')
    msg = pres.friendly_engine_reason(raw)
    assert "未声明上下文窗口" not in msg, msg
    assert "中断" in msg or "连接" in msg


def test_esc_hint_reflects_approval_deny_instead_of_stop_when_approval_active(app, tmp_path, monkeypatch):
    from pet.assistant import harness_session as hsm
    from pet.assistant.k32_ui.panel import K32RecoveredPanel

    cfg = Config(base=tmp_path / "cfg")
    cfg.set("assistant_harness_engine", hsm.ENGINE_OFF)
    cfg.set("chat_agent_write_root", str(tmp_path))
    cfg.save()
    win = K32RecoveredPanel(cfg, workspace=str(tmp_path))
    monkeypatch.setattr(win.controller, "is_busy", lambda: True)
    try:
        win.show()
        win.composer.set_running(True)
        _pump_qt(app, 40)
        assert "Esc 停止" in win.composer.hint_lab.text()

        win._approval_active = True
        win._sync_decision_visibility()
        _pump_qt(app, 30)
        assert "拒绝" in win.composer.hint_lab.text() and "Esc 停止" not in win.composer.hint_lab.text(), win.composer.hint_lab.text()

        win._approval_active = False
        win._sync_decision_visibility()
        _pump_qt(app, 30)
        assert "Esc 停止" in win.composer.hint_lab.text()
    finally:
        win._close_confirmed = True
        win.close()
        _pump_qt(app, 80)


def test_sidebar_meta_does_not_label_event_count_as_conversation_rounds(app, tmp_path):
    from pet.assistant import harness_session as hsm
    from pet.assistant.k32_ui.panel import K32RecoveredPanel

    cfg = Config(base=tmp_path / "cfg")
    cfg.set("assistant_harness_engine", hsm.ENGINE_OFF)
    cfg.set("chat_agent_write_root", str(tmp_path))
    cfg.save()
    win = K32RecoveredPanel(cfg, workspace=str(tmp_path))
    try:
        win._sessions_cache = (
            SimpleNamespace(session_id="session:abc123", title="初始标题", turns=87,
                            updated_at="2026-12-24T09:00:00", workspace=str(tmp_path)),
        )
        win._refresh_session_views()
        _pump_qt(app, 30)
        row = win.sidebar.rows[0]
        assert "轮" not in row.meta_lab.text(), row.meta_lab.text()
    finally:
        win._close_confirmed = True
        win.close()
        _pump_qt(app, 80)


def test_backend_session_index_title_does_not_drift_to_latest_prompt(app, tmp_path, monkeypatch):
    from pet.assistant import harness_session as hsm
    from pet.assistant import harness_sessions as hss
    from pet.assistant.k32_ui.backend import K32BackendController

    cfg = Config(base=tmp_path / "cfg")
    monkeypatch.setattr(K32BackendController, "ensure_ready", lambda self: None)
    ctrl = K32BackendController(cfg)
    sid = "session:title-drift-test-0001"
    try:
        t1 = ctrl._index_title_for_turn(sid, "第一轮初始目标：整理回滚说明\n更多细节")
        assert "第一轮初始目标" in t1
        hss.note_session(cfg, sid, title=t1, workspace=str(tmp_path))
        t2 = ctrl._index_title_for_turn(sid, "第三轮完全不同的最新追问")
        assert t2 == "", "已有标题后不应把最新一句作为新标题覆盖"
        hss.note_session(cfg, sid, title=t2, state=hss.STATE_IDLE, workspace=str(tmp_path))
        rows = [m for m in hss.list_sessions(cfg) if m.session_id == sid]
        assert rows and "第一轮初始目标" in rows[0].title, [m.title for m in rows]
    finally:
        ctrl.close_backend()


def _make_focus_panel(app, tmp_path):
    from pet.assistant import harness_session as hsm
    from pet.assistant.k32_ui.panel import K32RecoveredPanel

    cfg = Config(base=tmp_path / "cfg")
    cfg.set("assistant_harness_engine", hsm.ENGINE_OFF)
    cfg.set("chat_agent_write_root", str(tmp_path))
    cfg.save()
    win = K32RecoveredPanel(cfg, workspace=str(tmp_path))
    win.show()
    win.activateWindow()
    _pump_qt(app, 60)
    return win


def _close_focus_panel(app, win):
    win._close_confirmed = True
    win.close()
    _pump_qt(app, 80)


def _present_focus_approval(win, rid):
    win._on_approval_presented(SimpleNamespace(
        request_id=rid, child_task="", summary="fs.write on note.txt",
        raw={"toolName": "fs.write", "arguments": {"path": "note.txt", "content": "x"}},
    ))


@pytest.mark.parametrize("kind", ["approval", "question"])
def test_deferred_focus_recovers_after_timer_fires_before_target_visible(app, tmp_path, kind):
    from PySide6.QtCore import Qt

    win = _make_focus_panel(app, tmp_path)
    try:
        if kind == "approval":
            _present_focus_approval(win, "rid-focus-visible")
            target = win.approval_dock.deny_btn
        else:
            win._on_question_presented(SimpleNamespace(
                question_id="q-focus-visible", question="选择后续方向",
                options=("方案甲", "方案乙"), default_answer=""))
            target = win.question_dock.defer_btn

        win.chat_primary.hide()
        win.header.perm_btn.setFocus(Qt.FocusReason.TabFocusReason)
        _pump_qt(app, 30)

        assert win.isVisible(), "不得通过隐藏主窗口伪造焦点恢复"
        assert not target.isVisible() and target.hasFocus() is False

        win.chat_primary.show()
        win.activateWindow()
        focused = _pump_until_qt(
            app, lambda: QApplication.focusWidget() is target and target.hasFocus(), timeout_s=2.0)
        assert focused, f"{kind} 在 timer 0 时不可见后丢失安全焦点，当前焦点={QApplication.focusWidget()}"
        assert win._focus_target is None
        assert not win._focus_timer.isActive()
    finally:
        _close_focus_panel(app, win)


def test_deferred_focus_window_activate_and_dpr_recheck_only_while_pending(app, tmp_path):
    from PySide6.QtCore import QEvent, Qt

    win = _make_focus_panel(app, tmp_path)
    try:
        _present_focus_approval(win, "rid-dpr-activate")
        deny = win.approval_dock.deny_btn
        win.chat_primary.hide()
        _pump_qt(app, 20)

        QApplication.sendEvent(win, QEvent(QEvent.Type.WindowActivate))
        QApplication.sendEvent(win, QEvent(QEvent.Type.DevicePixelRatioChange))
        _pump_qt(app, 30)
        assert not deny.isVisible() and win.isVisible()
        assert win._focus_target is deny, "目标暂不可见时，timer/激活/DPR 结算后不能丢掉待补设请求"

        win.chat_primary.show()
        win.activateWindow()
        assert _pump_until_qt(app, lambda: QApplication.focusWidget() is deny and deny.hasFocus(), timeout_s=2.0)
        assert win._focus_target is None

        win.composer.edit.setFocus(Qt.FocusReason.TabFocusReason)
        _pump_qt(app, 20)
        QApplication.sendEvent(win, QEvent(QEvent.Type.DevicePixelRatioChange))
        _pump_qt(app, 40)
        assert QApplication.focusWidget() is win.composer.edit, "已结算的审批焦点请求不能在 DPR 变化后抢回 composer 焦点"
    finally:
        _close_focus_panel(app, win)


def test_deferred_focus_cancelled_on_page_defer_and_dismiss_keeps_composer(app, tmp_path):
    from PySide6.QtCore import Qt

    win = _make_focus_panel(app, tmp_path)
    try:
        _present_focus_approval(win, "rid-stale-page")
        deny = win.approval_dock.deny_btn
        win.chat_primary.hide()
        _pump_qt(app, 20)
        win._on_approval_presented(None)
        assert win._focus_target is None and not win._focus_timer.isActive()
        win.chat_primary.show()
        win.composer.edit.setFocus(Qt.FocusReason.TabFocusReason)
        _pump_qt(app, 40)
        assert QApplication.focusWidget() is win.composer.edit

        _present_focus_approval(win, "rid-stale-page-2")
        win.chat_primary.hide()
        _pump_qt(app, 20)
        win.show_page(win.PAGE_SETTINGS, settings_tab="models")
        assert win._focus_target is None and not win._focus_timer.isActive()
        win.header.perm_btn.setFocus(Qt.FocusReason.TabFocusReason)
        _pump_qt(app, 40)
        assert win.current_page == win.PAGE_SETTINGS
        assert QApplication.focusWidget() is not deny

        win.show_page(win.PAGE_CHAT)
        win._on_question_presented(SimpleNamespace(
            question_id="q-defer-boundary", question="是否继续",
            options=("继续", "暂停"), default_answer=""))
        defer_btn = win.question_dock.defer_btn
        win.chat_primary.hide()
        _pump_qt(app, 20)
        win.question_dock.defer()
        assert not win.question_bar.isHidden()
        assert win._focus_target is None and not win._focus_timer.isActive()

        win.chat_primary.show()
        win.composer.edit.setFocus(Qt.FocusReason.TabFocusReason)
        _pump_qt(app, 40)
        assert QApplication.focusWidget() is win.composer.edit
        assert QApplication.focusWidget() is not defer_btn
    finally:
        _close_focus_panel(app, win)


def test_approval_focus_recovery_preserves_esc_deny(app, tmp_path, monkeypatch):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    win = _make_focus_panel(app, tmp_path)
    decisions = []
    monkeypatch.setattr(win.controller, "undo_active_restore_pending", lambda: False)
    monkeypatch.setattr(
        win.controller, "answer_approval",
        lambda rid, decision: decisions.append((rid, decision)))
    try:
        _present_focus_approval(win, "rid-esc-safe")
        deny = win.approval_dock.deny_btn
        win.chat_primary.hide()
        _pump_qt(app, 20)
        win.chat_primary.show()
        win.activateWindow()
        assert _pump_until_qt(app, lambda: QApplication.focusWidget() is deny, timeout_s=2.0)

        QTest.keyClick(deny, Qt.Key.Key_Escape)
        _pump_qt(app, 30)
        assert decisions == [("rid-esc-safe", "deny")]
        assert win._focus_target is None and not win._focus_timer.isActive()
    finally:
        _close_focus_panel(app, win)


def _assert_approval_buttons_enabled(app, host, dock, check_focus):
    from PySide6.QtCore import Qt

    buttons = (dock.deny_btn, dock.once_btn, dock.remember_btn)
    for b in buttons:
        assert b.isEnabled(), f"{b.text()} 在恢复状态后仍禁用"
        assert b.focusPolicy() != Qt.FocusPolicy.NoFocus
    if not check_focus:
        return

    host.activateWindow()
    for b in (dock.deny_btn, dock.remember_btn):
        b.setFocus(Qt.FocusReason.TabFocusReason)
        assert _pump_until_qt(app, lambda b=b: b.hasFocus(), timeout_s=1.5), f"{b.text()} 可见但不可聚焦"

    once_was_hidden = not dock.once_btn.isVisible()
    if once_was_hidden:
        dock.once_btn.show()
    dock.once_btn.setFocus(Qt.FocusReason.TabFocusReason)
    once_focused = _pump_until_qt(app, lambda: dock.once_btn.hasFocus(), timeout_s=1.5)
    if once_was_hidden:
        dock.once_btn.hide()
    assert once_focused, "once_btn 在启用后仍不可聚焦"
    dock.deny_btn.setFocus(Qt.FocusReason.TabFocusReason)


def test_approval_dock_button_state_recovers_across_submitting_reset_present(app):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QVBoxLayout, QWidget

    from pet.assistant.k32_ui.identity import ApprovalDock

    host = QWidget()
    host.resize(760, 320)
    lay = QVBoxLayout(host)
    dock = ApprovalDock()
    lay.addWidget(dock)
    decided = []
    dock.decided.connect(decided.append)
    host.show()
    host.activateWindow()
    try:
        _pump_qt(app, 40)
        for cycle in range(3):
            dock.present(request_id=f"dock-rid-{cycle}", title=f"第 {cycle + 1} 次授权")
            _pump_qt(app, 20)
            _assert_approval_buttons_enabled(app, host, dock, check_focus=True)
            assert dock.pending.isVisible() and not dock.receipt.isVisible()
            assert dock.deny_btn.hasFocus()

            dock.show_submitting()
            _pump_qt(app, 10)
            for b in (dock.deny_btn, dock.once_btn, dock.remember_btn):
                assert not b.isEnabled(), "提交中按钮必须保持禁用"
            dock.deny_btn.setFocus(Qt.FocusReason.TabFocusReason)
            assert not dock.deny_btn.hasFocus()
            dock.deny_btn.click()
            assert decided == []

            if cycle % 2 == 0:
                dock.show_receipt("已提交", True)
                _pump_qt(app, 10)
                assert dock.receipt.isVisible() and dock.pending.isHidden()
                dock.reset()
                for b in (dock.deny_btn, dock.once_btn, dock.remember_btn):
                    assert b.isEnabled(), "reset 后按钮启用态应恢复，供下一次审批使用"
                assert dock.isHidden() and dock.pending.isHidden() and dock.receipt.isHidden()
                assert dock._decision is None and dock._request_id == ""
            else:
                dock.show_receipt("已提交", True)
                _pump_qt(app, 10)
                assert dock.receipt.isVisible() and dock.pending.isHidden()
    finally:
        host.close()
        _pump_qt(app, 40)


@pytest.mark.parametrize("between", ["turn_reset", "direct_present"])
def test_panel_consecutive_approvals_restore_safe_focus_and_block_duplicate_submit(app, tmp_path, monkeypatch, between):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    win = _make_focus_panel(app, tmp_path)
    calls = []
    monkeypatch.setattr(win.controller, "undo_active_restore_pending", lambda: False)
    monkeypatch.setattr(
        win.controller, "answer_approval",
        lambda rid, decision: calls.append((rid, decision)))
    dock = win.approval_dock
    try:
        _present_focus_approval(win, "consec-1")
        assert _pump_until_qt(app, lambda: QApplication.focusWidget() is dock.deny_btn, timeout_s=2.0)
        _assert_approval_buttons_enabled(app, win, dock, check_focus=True)

        dock.choose("once")
        assert win._approval_submitting and dock._decision is not None
        for b in (dock.deny_btn, dock.once_btn, dock.remember_btn):
            assert not b.isEnabled()
        win._on_approval_presented(None)
        dock.deny_btn.click()
        QTest.keyClick(dock.deny_btn, Qt.Key.Key_Escape)
        win._on_approval_decided("deny")
        _pump_qt(app, 30)
        assert calls == [("consec-1", "allow")], "提交中不得重复提交"
        for b in (dock.deny_btn, dock.once_btn, dock.remember_btn):
            assert not b.isEnabled(), "提交中收到重复信号不能提前解锁按钮"

        win._on_approval_receipt("已允许这一次", True)
        assert dock.receipt.isVisible() and dock.pending.isHidden()
        assert not win._approval_active and not win._approval_submitting

        if between == "turn_reset":
            win._on_turn_finished(object(), win.controller._session_id, "completed")
            # 正向回执在回合快速结束后仍保留一段可读窗口，自动消散后才清干净
            assert dock.isVisibleTo(win) and dock.receipt.isVisibleTo(win)
            win._expire_approval_receipt_hold()
            assert dock.isHidden() and dock._decision is None
            _assert_approval_buttons_enabled(app, win, dock, check_focus=False)

        _present_focus_approval(win, "consec-2")
        win.chat_primary.hide()
        _pump_qt(app, 20)
        win.chat_primary.show()
        win.activateWindow()
        _assert_approval_buttons_enabled(app, win, dock, check_focus=True)
        assert _pump_until_qt(app, lambda: QApplication.focusWidget() is dock.deny_btn, timeout_s=2.0)
        assert dock._decision is None and not dock.receipt.isVisible() and dock.pending.isVisible()

        QTest.keyClick(dock.deny_btn, Qt.Key.Key_Escape)
        _pump_qt(app, 30)
        assert calls[-1] == ("consec-2", "deny")
        for b in (dock.deny_btn, dock.once_btn, dock.remember_btn):
            assert not b.isEnabled()

        win._on_approval_receipt("已拒绝", True)
        dock.reset()
        _assert_approval_buttons_enabled(app, win, dock, check_focus=False)
        win._approval_active = False
        win._approval_submitting = False
        win._approval_receipt_ok = False

        _present_focus_approval(win, "consec-3")
        _assert_approval_buttons_enabled(app, win, dock, check_focus=True)
        assert _pump_until_qt(app, lambda: QApplication.focusWidget() is dock.deny_btn, timeout_s=2.0)
        dock.remember_btn.click()
        _pump_qt(app, 30)
        assert calls[-1] == ("consec-3", "allow")
        for b in (dock.deny_btn, dock.once_btn, dock.remember_btn):
            assert not b.isEnabled()
    finally:
        _close_focus_panel(app, win)


# ------------------------------------------------------------------ P2 回归补充
def _pixel_diff(img_a, img_b) -> int:
    from PySide6.QtGui import QImage
    a = img_a.convertToFormat(QImage.Format.Format_RGB32)
    b = img_b.convertToFormat(QImage.Format.Format_RGB32)
    if a.width() != b.width() or a.height() != b.height():
        return -1
    ba = bytes(a.bits()[:a.sizeInBytes()])
    bb = bytes(b.bits()[:b.sizeInBytes()])
    return sum(1 for i in range(0, len(ba), 4) if ba[i:i + 4] != bb[i:i + 4])


def test_fish_batch_and_mixed_spawn_never_cross_assign_with_empty_operations():
    batch_row = SimpleNamespace(
        operation_id="op-batch", tool_name="task.spawn",
        summary="2 children are running",
        target="task.spawn:session:s/branch:main",
        arguments_preview='{"shared":{"goal":"共同目标"},"tasks":[{"task":"批任务甲"},{"task":"批任务乙"}]}',
        output_ref={"digest": "sha256:batch-1"})
    single_row = SimpleNamespace(
        operation_id="op-single", tool_name="task.spawn",
        summary="child task:s1 is spawned (4 request(s) reserved)",
        target="task.spawn:session:s/branch:main",
        arguments_preview='{"task":"先派的单个任务A"}',
        output_ref={"digest": "sha256:single-1"})
    tools = (batch_row, single_row)
    body = '{"kind":"batch","items":[{"index":0,"taskId":"task:b1","started":true},' \
           '{"index":1,"taskId":"task:b2","started":true}]}'
    bmap = pres.spawn_batch_objective_map(batch_row.arguments_preview, body)
    assert bmap == {"task:b1": "批任务甲", "task:b2": "批任务乙"}

    # 显示顺序乱序且 operations 全空：每个成员仍只拿自己的原话
    children = [tt.ChildRow(task_id=tid, status="running", order=i, progress_note="model")
                for i, tid in enumerate(("task:s1", "task:b2", "task:b1"))]
    got = [pres.child_objective_from_tools(tools, c, batch_map=bmap) for c in children]
    assert got == ["先派的单个任务A", "批任务乙", "批任务甲"], got

    # batch_map 未就绪 / 缺失时安全回落本成员 note，绝不拿单发任务 A 的原话
    for c in children[1:]:
        obj = pres.child_objective_from_tools(tools, c, batch_map={})
        assert obj == "", (c.task_id, obj)
        view = pres.fish_row_view(
            tt.ChildRow(task_id=c.task_id, status="running", note="本成员自己的回报", progress_note="model"),
            0, objective=obj)
        assert view["task"] == "本成员自己的回报"


def test_spawn_batch_objective_map_rejects_partial_or_sharded_shapes():
    body = '{"items":[{"index":0,"taskId":"task:1"},{"index":1,"taskId":"task:2"}]}'
    # 合法无分片正常映射
    ok_preview = '{"shared":{"goal":"g"},"tasks":[{"task":"一"},{"task":"二"}]}'
    assert pres.spawn_batch_objective_map(ok_preview, body) == {"task:1": "一", "task:2": "二"}
    # 预览截断非完整 JSON、条数不一致、index 越界、shards 展开 → 一律不猜，返回 {}
    assert pres.spawn_batch_objective_map('{"tasks":[{"task":"一"},{"task":"二', body) == {}
    assert pres.spawn_batch_objective_map('{"tasks":[{"task":"一"}]}', body) == {}
    assert pres.spawn_batch_objective_map('{"tasks":[{"task":"一"},{"task":"二","shards":2}]}', body) == {}
    bad_idx = '{"items":[{"index":0,"taskId":"task:1"},{"index":5,"taskId":"task:2"}]}'
    assert pres.spawn_batch_objective_map(ok_preview, bad_idx) == {}
    assert pres.spawn_batch_objective_map(ok_preview, "not json") == {}


def test_tool_trace_group_manual_pin_survives_stream_and_failed_collapse(app):
    from pet.assistant.k32_ui.widgets import TraceGroup
    group = TraceGroup()
    group.show()
    s_done = {"key": "k1", "verb": "读文件", "state": "done", "expanded": False}
    group.set_rows([s_done])
    r1 = group.rows[0]
    assert r1.expanded is False
    # 用户手动展开
    r1.head.clicked.emit()
    assert r1.expanded is True and group._user_pinned.get("k1") is True
    # 下一帧流式默认收起参数仍为 False，用户钉住保留
    group.set_rows([dict(s_done, state="running", expanded=False)])
    assert group.rows[0].expanded is True

    s_fail = {"key": "k2", "verb": "写文件", "state": "failed", "expanded": True, "meta": "失败"}
    group.set_rows([s_fail])
    rf = group.rows[0]
    assert rf.expanded is True, "失败工具默认展开原因"
    rf.head.clicked.emit()  # 用户手动收起失败行
    assert rf.expanded is False and group._user_pinned.get("k2") is False
    group.set_rows([dict(s_fail, output="又推了一帧失败详情", expanded=True)])
    assert group.rows[0].expanded is False, "手动收起的失败行不得被下一帧重新强拉展开"
    group.close()
    group.deleteLater()
    app.processEvents()


def test_approval_dock_left_right_cycles_among_visible_buttons(app):
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QVBoxLayout, QWidget

    from pet.assistant.k32_ui.identity import ApprovalDock
    host = QWidget()
    lay = QVBoxLayout(host)
    dock = ApprovalDock()
    lay.addWidget(dock)
    host.resize(600, 360)
    host.show()
    host.activateWindow()
    dock.present(request_id="req-1", title="允许写文件吗", action_desc="写文件", target_desc="a.txt")
    app.processEvents()
    assert dock.deny_btn.hasFocus()
    # 精确断言焦点对象循环：deny → remember → deny → Left 回 remember（隐藏的 once_btn 跳过）
    dock.deny_btn.setFocus(Qt.FocusReason.OtherFocusReason)
    dock.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Right, Qt.KeyboardModifier.NoModifier))
    assert QApplication.focusWidget() is dock.remember_btn and dock.remember_btn.hasFocus()
    dock.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Right, Qt.KeyboardModifier.NoModifier))
    assert QApplication.focusWidget() is dock.deny_btn and dock.deny_btn.hasFocus()
    dock.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Left, Qt.KeyboardModifier.NoModifier))
    assert QApplication.focusWidget() is dock.remember_btn
    host.close()
    host.deleteLater()
    app.processEvents()


def test_composer_empty_input_disabled_but_attachment_and_running_sendable(app):
    from pet.assistant.k32_ui.widgets import Composer
    comp = Composer()
    comp.show()
    app.processEvents()
    comp.edit.setPlainText("")
    comp.set_running(False)
    app.processEvents()
    assert comp.send_btn.isEnabled() is False and comp.send_btn.property("empty") is True
    comp.edit.setPlainText("   ")
    comp.update_send_state()
    assert comp.send_btn.isEnabled() is False
    comp.attachment_paths.append("D:/tmp/fake-image.png")
    comp.update_send_state()
    assert comp.send_btn.isEnabled() is True and comp.send_btn.property("empty") is False
    comp.set_running(True)
    assert comp.send_btn.isEnabled() is True and comp.send_btn.property("running") is True
    comp.set_running(False)
    comp.attachment_paths.clear()
    comp.update_send_state()
    assert comp.send_btn.isEnabled() is False
    comp.close()
    comp.deleteLater()
    app.processEvents()


@pytest.mark.skipif(sys.platform != "win32", reason="原生前台窗口焦点像素测试仅 Windows")
def test_k32_navbtn_focus_ring_has_pixel_change_without_geometry_shift(app):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QPushButton, QVBoxLayout

    from pet.assistant.k32_ui.theme import STYLESHEET
    for active in (False, True):
        host = __import__("PySide6.QtWidgets", fromlist=["QWidget"]).QWidget()
        host.setStyleSheet(STYLESHEET)
        lay = QVBoxLayout(host)
        other = QPushButton("别的按钮")
        lay.addWidget(other)
        btns = []
        for _ in range(2):
            b = QPushButton("对话")
            b.setObjectName("navBtn")
            b.setProperty("active", active)
            lay.addWidget(b)
            btns.append(b)
        host.resize(280, 200)
        host.show()
        host.raise_()
        host.activateWindow()
        import ctypes
        hwnd = int(host.winId())
        for _ in range(50):
            if sys.platform == "win32":
                ctypes.windll.user32.SetForegroundWindow(hwnd)
            app.processEvents()
            if host.isActiveWindow():
                break
            QTest.qWait(10)
        assert host.isActiveWindow()
        b = btns[0]
        other.setFocus(Qt.FocusReason.OtherFocusReason)
        app.processEvents()
        size0 = b.size()
        img0 = b.grab().toImage()
        for _ in range(50):
            ctypes.windll.user32.SetForegroundWindow(hwnd)
            b.setFocus(Qt.FocusReason.TabFocusReason)
            app.processEvents()
            if b.hasFocus():
                break
            QTest.qWait(10)
        assert b.hasFocus() is True, (
            host.isActiveWindow(), b.isEnabled(), b.focusPolicy(),
            other.hasFocus(), QApplication.focusWidget(),
        )
        img1 = b.grab().toImage()
        assert b.size() == size0, "focus 不得改变控件宽高几何"
        assert _pixel_diff(img0, img1) > 0, f"navBtn(active={active}) 焦点前后像素零变化"
        host.close()
        host.deleteLater()
        app.processEvents()


def test_failed_tool_meta_renders_danger_color_not_muted(app):
    from PySide6.QtGui import QPalette
    from PySide6.QtWidgets import QVBoxLayout

    from pet.assistant.k32_ui.theme import STYLESHEET, C
    from pet.assistant.k32_ui.widgets import ToolTraceRow
    host = __import__("PySide6.QtWidgets", fromlist=["QWidget"]).QWidget()
    host.setStyleSheet(STYLESHEET)
    lay = QVBoxLayout(host)
    row = ToolTraceRow("file", "写文件", "a.txt", "failed", "权限被拒", "echo x", "失败原因")
    lay.addWidget(row)
    host.resize(600, 160)
    host.show()
    app.processEvents()
    colour = row.meta_lab.palette().color(QPalette.ColorRole.WindowText).name().upper()
    assert colour == C["danger"].upper(), (colour, C["danger"])
    row.set_state("running")
    app.processEvents()
    row.update_row(kind_icon="file", verb="写文件", target="a.txt", state="failed", meta="失败")
    app.processEvents()
    colour2 = row.meta_lab.palette().color(QPalette.ColorRole.WindowText).name().upper()
    assert colour2 == C["danger"].upper(), colour2
    host.close()
    host.deleteLater()
    app.processEvents()


# ------------------------------------------------------------------ P2-A 批量 blob 缓存控制器级回归
def _p2ab_batch_row(i: int, n_tasks: int = 2):
    import json as _json
    tasks = [{"task": f"批任务-{i}-{j}"} for j in range(n_tasks)]
    preview = _json.dumps({"shared": {"goal": "g"}, "tasks": tasks}, ensure_ascii=False)
    body = _json.dumps({
        "kind": "batch", "total": n_tasks,
        "items": [{"index": j, "taskId": f"task:{i}-{j}"} for j in range(n_tasks)],
    }, ensure_ascii=False)
    row = SimpleNamespace(
        operation_id=f"op-batch-{i}", tool_name="task.spawn",
        summary=f"{n_tasks} children are running", arguments_preview=preview,
        output_ref={"digest": f"sha256:{i + 1:064x}"})
    return row, body


def _make_batch_ctrl(app, tmp_path, monkeypatch):
    from pet.assistant.k32_ui.backend import K32BackendController
    monkeypatch.setattr(K32BackendController, "ensure_ready", lambda self: None)
    cfg = Config(base=tmp_path / "cfg")
    cfg.set("assistant_harness_exec_tier", "workspace")
    cfg.save()
    ctrl = K32BackendController(cfg)
    return ctrl


def test_batch_blob_cache_70_rows_never_loops_and_does_not_evict_current(app, tmp_path, monkeypatch):
    ctrl = _make_batch_ctrl(app, tmp_path, monkeypatch)
    bodies = {}
    reads = []
    lock = __import__("threading").Lock()

    class Client:
        def read_blob_text(self, d, max_bytes=0):
            with lock:
                reads.append(d)
            return bodies[d]

    rows = []
    for i in range(70):
        r, body = _p2ab_batch_row(i)
        rows.append(r)
        bodies[r.output_ref["digest"]] = body

    emits = []
    def on_fish(_rows):
        emits.append(1)
        ctrl.batch_spawn_objectives(rows)

    ctrl._fish_client = Client()
    ctrl.fishMembersChanged.connect(on_fish)
    try:
        ctrl.batch_spawn_objectives(rows)
        _pump_until_qt(app, lambda: len(reads) == 70 and not ctrl._batch_spawn_inflight
                       and len(emits) >= 70, 5.0)
        r0, e0 = len(reads), len(emits)
        # 连续紧密泵事件循环两轮，检查后续读取/重绘增量严格为 0（旧代码 65>64 淘汰回环会暴涨）
        _pump_qt(app, 250)
        r_mid = len(reads)
        _pump_qt(app, 250)
        r1, e1 = len(reads), len(emits)
        assert r0 <= 70 and r_mid == r0 and r1 == r0, (r0, r_mid, r1)
        assert e0 == e1, (e0, e1)
        assert len(ctrl._batch_spawn_maps) == 70, "仍在当前 tools_all 中的缓存条目不应被淘汰"
        # 同 key 多次手动重复渲染也只读一次
        for _ in range(5):
            ctrl.batch_spawn_objectives(rows)
        _pump_qt(app, 100)
        assert len(reads) == r1
    finally:
        ctrl.close_backend()


def test_batch_blob_cache_same_key_read_only_once_across_renders(app, tmp_path, monkeypatch):
    ctrl = _make_batch_ctrl(app, tmp_path, monkeypatch)
    rows_bodies = [_p2ab_batch_row(300 + i) for i in range(3)]
    rows = [r for r, _b in rows_bodies]
    bodies = {r.output_ref["digest"]: body for r, body in rows_bodies}
    calls = []

    class Client:
        def read_blob_text(self, d, max_bytes=0):
            calls.append(d)
            return bodies[d]

    ctrl._fish_client = Client()
    ctrl.fishMembersChanged.connect(lambda _r: ctrl.batch_spawn_objectives(rows))
    try:
        for _ in range(15):
            ctrl.batch_spawn_objectives(rows)
        assert _pump_until_qt(app, lambda: len(calls) == 3 and not ctrl._batch_spawn_inflight, 5.0), calls
        _pump_qt(app, 200)
        assert sorted(calls) == sorted(bodies.keys()) and len(calls) == 3, calls
        assert len(ctrl._batch_spawn_maps) == 3
    finally:
        ctrl.close_backend()


def test_batch_blob_cache_failed_or_empty_parse_never_retries_or_redraws(app, tmp_path, monkeypatch):
    ctrl = _make_batch_ctrl(app, tmp_path, monkeypatch)
    r_ok, body_ok = _p2ab_batch_row(101)
    r_fail = SimpleNamespace(operation_id="op-fail", tool_name="task.spawn",
                             summary="2 children are running",
                             arguments_preview=r_ok.arguments_preview,
                             output_ref={"digest": "sha256:bad1"})
    r_empty = SimpleNamespace(operation_id="op-empty", tool_name="task.spawn",
                              summary="2 children are running",
                              arguments_preview=r_ok.arguments_preview,
                              output_ref={"digest": "sha256:empty2"})
    r_fail2 = SimpleNamespace(operation_id="op-fail2", tool_name="task.spawn",
                              summary="2 children are running",
                              arguments_preview=r_ok.arguments_preview,
                              output_ref={"digest": "sha256:bad9"})
    rows = [r_ok, r_fail, r_empty, r_fail2]
    bodies = {r_ok.output_ref["digest"]: body_ok}
    calls = []

    class Client2:
        def read_blob_text(self, d, max_bytes=0):
            calls.append(d)
            if "bad" in d:
                raise RuntimeError("boom read")
            return bodies.get(d, "{}")

    ctrl._fish_client = Client2()
    emits = []
    def on_fish(_rows):
        emits.append(1)
        ctrl.batch_spawn_objectives(rows)
    ctrl.fishMembersChanged.connect(on_fish)
    try:
        for _ in range(10):
            ctrl.batch_spawn_objectives(rows)
        _pump_until_qt(app, lambda: len(calls) >= 4 and not ctrl._batch_spawn_inflight, 5.0)
        c0 = len(calls)
        _pump_qt(app, 250)
        assert len(calls) == c0, f"失败/空结果在后续帧被重读：{c0} -> {len(calls)}"
        assert len(calls) == 4, f"每个 key 只应尝试一次：{calls}"
        assert len(emits) == 1 and emits == [1], f"空解析/失败结果触发了多余重绘：{len(emits)} 次"
        merged = ctrl.batch_spawn_objectives(rows)
        assert len(merged) == 2 and all("批任务" in v for v in merged.values()), merged
    finally:
        ctrl.close_backend()


def test_batch_blob_cache_session_switch_clears_and_stale_worker_cannot_pollute(app, tmp_path, monkeypatch):
    import threading
    ctrl = _make_batch_ctrl(app, tmp_path, monkeypatch)
    gate_old = threading.Event()
    started_old = []
    finished_old = []

    r_new, body_new = _p2ab_batch_row(500)
    old_rows, bodies_map = [], {}
    for i in range(3):
        ro, bo = _p2ab_batch_row(600 + i)
        old_rows.append(ro)
        bodies_map[ro.output_ref["digest"]] = (bo, gate_old)
    bodies_map[r_new.output_ref["digest"]] = (body_new, None)

    class Client:
        def read_blob_text(self, d, max_bytes=0):
            body, gate = bodies_map[d]
            if gate is not None:
                started_old.append(d)
                gate.wait(timeout=5.0)
            text = body
            if gate is not None:
                finished_old.append(d)
            return text

    ctrl._fish_client = Client()
    ctrl.batch_spawn_objectives(old_rows)
    assert _pump_until_qt(app, lambda: len(started_old) == 3, 5.0), "旧会话 3 个 worker 已进入读取"

    # 真实切会话清理路径（switch_session 内部调用的同一方法）
    ctrl._cancel_incoming_for_switch("session:next-session")
    new_emits = []
    ctrl.fishMembersChanged.connect(lambda _r: new_emits.append(1))
    # 新会话先派一个批量行并成功渲染，随后旧会话 worker 才晚到
    ctrl.batch_spawn_objectives([r_new])
    assert _pump_until_qt(app, lambda: len(new_emits) == 1 and not ctrl._batch_spawn_inflight, 5.0), (
        len(new_emits), len(ctrl._batch_spawn_inflight))
    cache_after_new = dict(ctrl._batch_spawn_maps)
    assert cache_after_new, "新会话有效缓存应有内容"
    emits_after_new = len(new_emits)

    gate_old.set()
    assert _pump_until_qt(app, lambda: len(finished_old) == 3, 5.0), "旧会话 worker 已结束"
    _pump_qt(app, 250)
    assert ctrl._batch_spawn_maps == cache_after_new, "旧会话晚到回调写入了新会话缓存"
    assert len(new_emits) == emits_after_new, "旧会话晚到回调触发了新会话多余重绘"
    for m in ctrl._batch_spawn_maps.values():
        assert "批任务-600-" not in str(m), m
    ctrl.close_backend()
# ---------------------------------------------------------------------------
# K3.2 Round 2: 失败原因内联、真实工具动词、审批等高与提交中文案、侧栏省略、提示消散
# ---------------------------------------------------------------------------


def test_round2_failure_notice_spec_maps_causes_and_settings_gate():
    fn = getattr(pres, "failure_notice_spec", None)
    assert callable(fn), "presentation.failure_notice_spec 尚未提供"

    auth = fn(SimpleNamespace(
        terminal_state="failed", summary="这一轮没做成", summary_kind="failed",
        summary_detail="Internal: upstream 401 unauthorized: invalid api key (deterministic script failure)",
    ))
    assert auth["visible"] is True
    assert "密钥" in auth["reason"] or "401" in auth["reason"], auth
    assert "Internal:" not in auth["detail"] and "unauthorized" not in auth["reason"].lower()
    assert auth["show_settings"] is True

    rate = fn(SimpleNamespace(
        terminal_state="failed", summary="这一轮没做成", summary_kind="failed",
        summary_detail="upstream 429 too many requests: rate limit exceeded",
    ))
    assert rate["visible"] and rate["reason"] and rate["show_settings"] is False, rate

    timeout = fn(SimpleNamespace(
        terminal_state="failed", summary="这一轮没做成", summary_kind="failed",
        summary_detail="ProviderError: request timed out after 60000ms",
    ))
    assert "超时" in timeout["reason"] and timeout["show_settings"] is False, timeout

    fault = fn(SimpleNamespace(
        terminal_state="failed", summary="连接中断，未完成", summary_kind="failed",
        summary_detail="",
    ))
    assert fault["visible"] and fault["reason"] and "Internal:" not in fault["detail"], fault
    assert fault["show_settings"] is False

    refused = fn(SimpleNamespace(
        terminal_state="failed", summary="本轮回复未完成", summary_kind="failed",
        summary_detail="fs.write ended not_started · permission_denied; no verification spec was supplied, so nothing judged this turn's work and completion cannot be claimed",
    ))
    assert refused["detail"] == "" and refused["reason"] == "这一步操作未被允许，未执行", refused
    cn_detail = fn(SimpleNamespace(
        terminal_state="failed", summary="连接中断，未完成", summary_kind="failed",
        summary_detail="模型服务暂时不可用（503）：稍后可以直接重试这一句",
    ))
    assert cn_detail["detail"] == "模型服务暂时不可用（503）：稍后可以直接重试这一句", cn_detail


def test_round2_builtin_tool_verbs_cover_verified_harness_tools():
    verified = (
        "user.ask", "goal.create", "goal.update", "goal.list", "goal.read",
        "recall", "skill.list", "skill.read", "skill.update",
        "memory.query", "memory.read", "exec.start", "exec.list", "exec.stop",
        "task.merge", "task.resume", "task.send", "wait",
    )
    for name in verified:
        verb = pres.verb_for_tool(name)
        assert verb != "调用工具" and "." not in verb and name not in verb, (name, verb)
    assert pres.verb_for_tool("task.unknown_internal") == "调用工具"
    assert pres.verb_for_tool("totally.unknown") == "调用工具"


def test_round2_turn_block_failure_banner_renders_reason_actions_and_recovers(app):
    from PySide6.QtWidgets import QVBoxLayout, QWidget

    from pet.assistant.k32_ui.theme import STYLESHEET
    from pet.assistant.k32_ui.turn_block import TurnBlock

    host = QWidget()
    host.setStyleSheet(STYLESHEET)
    host.resize(860, 420)
    lay = QVBoxLayout(host)
    tb = TurnBlock(prompt="核对配置", model_label="m-test", running=False)
    lay.addWidget(tb)
    host.show()
    retries, opens = [], []
    tb.retryRequested.connect(retries.append)
    tb.openModelSettingsRequested.connect(lambda: opens.append(1))
    try:
        tb.apply_view(SimpleNamespace(
            terminal_state="failed", summary="这一轮没做成", summary_kind="failed",
            summary_detail="Internal: upstream 401 unauthorized: invalid api key",
            answer_text="", tools=(), tools_total=0, verification_status="", reasoning="",
        ))
        app.processEvents()
        assert tb.failure_banner.isVisibleTo(tb)
        assert tb.failure_reason_lab.text() and ("密钥" in tb.failure_reason_lab.text() or "401" in tb.failure_reason_lab.text())
        assert "Internal:" not in tb.failure_detail_lab.text()
        assert tb.failure_settings_btn.isVisibleTo(tb)
        assert tb.status_label.text() == "未完成"
        assert not tb.retry_btn.isVisibleTo(tb), "卡内已有重试按钮时头部不重复摆重新生成"
        assert tb.failure_retry_btn.height() == tb.failure_settings_btn.height()

        tb.failure_retry_btn.click()
        tb.failure_settings_btn.click()
        assert retries == ["核对配置"] and opens == [1]

        tb.retry_btn.click()
        assert retries == ["核对配置", "核对配置"], "隐藏但仍 enabled 的头部 retry_btn.click() 兼容路径不能断"

        tb.apply_view(SimpleNamespace(
            terminal_state="", summary="", summary_kind="", answer_text="部分输出",
            tools=(), tools_total=0, verification_status="", reasoning="",
        ))
        app.processEvents()
        assert not tb.failure_banner.isVisibleTo(tb), "回到运行/流式态时失败横幅必须收起"

        tb.apply_view(SimpleNamespace(
            terminal_state="failed", summary="这一轮没做成", summary_kind="failed",
            summary_detail="the harness closed the connection: read reset",
            answer_text="", tools=(), tools_total=0, verification_status="", reasoning="",
        ))
        app.processEvents()
        assert tb.failure_banner.isVisibleTo(tb) and not tb.failure_settings_btn.isVisibleTo(tb)
    finally:
        host.close()
        _pump_qt(app, 30)


def test_round2_panel_banner_settings_opens_models_and_side_result_clears_notice(app, tmp_path):
    from pet.assistant import harness_session as hsm
    from pet.assistant.k32_ui.panel import K32RecoveredPanel

    cfg = Config(base=tmp_path / "cfg")
    cfg.set("assistant_harness_engine", hsm.ENGINE_OFF)
    cfg.set("chat_agent_write_root", str(tmp_path))
    cfg.save()
    win = K32RecoveredPanel(cfg, workspace=str(tmp_path))
    try:
        win.show()
        _pump_qt(app, 50)
        tb = win._make_turn_block("原始问题", "m", False)
        tb.openModelSettingsRequested.emit()
        _pump_qt(app, 30)
        assert win.current_page == win.PAGE_SETTINGS
        assert win.settings_page._category == "models"

        win.show_page(win.PAGE_CHAT)
        win._show_notice("已交给真实旁路回答，结果回来后会显示在右侧", False)
        _pump_qt(app, 10)
        assert win.composer.notice_lab.isVisible() or win.state_text()
        orig_show = win.side_question_ui.show_result
        win.side_question_ui.show_result = lambda value: None
        try:
            win._on_side_show_result(object())
        finally:
            win.side_question_ui.show_result = orig_show
        assert win.state_text() == "" and not win.composer.notice_lab.isVisible()
    finally:
        win._close_confirmed = True
        win.close()
        _pump_qt(app, 60)


def test_round2_approval_dock_equal_height_submitting_text_and_recovery(app):
    from PySide6.QtWidgets import QVBoxLayout, QWidget

    from pet.assistant.k32_ui.identity import ApprovalDock
    from pet.assistant.k32_ui.theme import STYLESHEET

    host = QWidget()
    host.setStyleSheet(STYLESHEET)
    host.resize(760, 360)
    lay = QVBoxLayout(host)
    dock = ApprovalDock()
    lay.addWidget(dock)
    host.show()
    buttons = (dock.deny_btn, dock.once_btn, dock.remember_btn)
    labels = {id(b): b.text() for b in buttons}
    try:
        _pump_qt(app, 30)
        for cycle in range(2):
            dock.present(request_id=f"r-{cycle}", title="写文件授权", can_remember=True)
            for b in buttons:
                b.show()
            _pump_qt(app, 30)
            heights = {b.height() for b in buttons}
            assert heights == {38} or len(heights) == 1 and next(iter(heights)) >= 32, (
                [b.height() for b in buttons], "审批按钮高度必须一致")
            assert all(b.text() == labels[id(b)] for b in buttons), "present 后按钮文案须恢复默认"

            dock.choose("remember" if cycle == 0 else "deny")
            dock.show_submitting()
            _pump_qt(app, 20)
            assert any("提交中" in b.text() for b in buttons), (
                [b.text() for b in buttons], "提交中必须在按钮上给出即时文案反馈")
            assert all(not b.isEnabled() for b in buttons)

            if cycle == 0:
                dock.mark_failed("提交未生效，请重试")
                _pump_qt(app, 20)
                assert all(b.isEnabled() for b in buttons)
                assert all(b.text() == labels[id(b)] for b in buttons), "失败后按钮文案须恢复"
            else:
                dock.show_receipt("已提交", True)
                dock.reset()
                assert all(b.text() == labels[id(b)] for b in buttons)
    finally:
        host.close()
        _pump_qt(app, 30)


def test_round2_session_row_elides_long_title_and_keeps_full_text(app):
    from PySide6.QtWidgets import QVBoxLayout, QWidget

    from pet.assistant.k32_ui.widgets import ElidedLabel, SessionRow

    full = "核对连接配置读写边界与模型供应商失败降级行为的长标题会话"
    host = QWidget()
    host.setFixedWidth(220)
    lay = QVBoxLayout(host)
    row = SessionRow("s-long", full, "刚刚")
    lay.addWidget(row)
    host.show()
    row.title_lab.setText(full)
    _pump_qt(app, 30)
    try:
        assert isinstance(row.title_lab, ElidedLabel)
        assert row.title_lab.text() == full
        assert row.title_lab.toolTip() == full, "被省略时悬停应给出完整标题"
    finally:
        host.close()


def test_round2_composer_hint_compact_and_nonwarn_state_notice_auto_clears(app, tmp_path, monkeypatch):
    from pet.assistant import harness_session as hsm
    from pet.assistant.k32_ui.panel import K32RecoveredPanel

    cfg = Config(base=tmp_path / "cfg")
    cfg.set("assistant_harness_engine", hsm.ENGINE_OFF)
    cfg.set("chat_agent_write_root", str(tmp_path))
    cfg.save()
    win = K32RecoveredPanel(cfg, workspace=str(tmp_path))
    monkeypatch.setattr(win.controller, "is_busy", lambda: True)
    try:
        win.show()
        win.composer.set_running(True)
        win._approval_active = True
        win._sync_decision_visibility()
        _pump_qt(app, 20)
        hint = win.composer.hint_lab.text()
        assert "拒绝" in hint and "排队" not in hint, hint

        win._approval_active = False
        win._sync_decision_visibility()
        _pump_qt(app, 20)
        assert win.composer.hint_lab.text() == "Esc 停止", win.composer.hint_lab.text()

        win._notice_clear_timer.stop()
        win._set_state("已切换到模型 test-next", kind="info")
        assert win._notice_clear_timer.isActive(), "非 warn 的 _set_state 提示也必须走 5 秒自动隐藏"

        # 空输入提示走统一 _show_notice（非 warn 也会自动消散）
        monkeypatch.setattr(win.controller, "is_busy", lambda: False)
        win.composer.edit.setPlainText("")
        win._notice_clear_timer.stop()
        win.on_send()
        assert win._notice_clear_timer.isActive(), "空输入提示也应走自动隐藏"
    finally:
        win._close_confirmed = True
        win.close()
        _pump_qt(app, 60)


def test_round2_theme_disabled_primary_has_border_and_warm_tokens():
    from pet.assistant.k32_ui.theme import STYLESHEET

    assert "#E8EDF5" not in STYLESHEET and "#94A0B5" not in STYLESHEET
    start = STYLESHEET.index("QPushButton#primarySmall:disabled")
    block = STYLESHEET[start:STYLESHEET.index("}", start)]
    assert "border-color:" in block and "border:" not in block.replace("border-color:", "")
def test_round2_question_dock_equal_height_and_submitting_recovery(app):
    from PySide6.QtWidgets import QVBoxLayout, QWidget

    from pet.assistant.k32_ui.decision_cards import QuestionDock
    from pet.assistant.k32_ui.theme import STYLESHEET

    host = QWidget()
    host.setStyleSheet(STYLESHEET)
    host.resize(860, 480)
    lay = QVBoxLayout(host)
    qd = QuestionDock()
    lay.addWidget(qd)
    host.show()
    try:
        qd.present()
        _pump_qt(app, 30)
        bs = [qd.defer_btn, qd.default_btn, qd.submit_btn]
        qd.default_btn.show()
        _pump_qt(app, 20)
        assert len({b.height() for b in bs}) == 1 and bs[0].height() == 38, [b.height() for b in bs]
        qd.submit()
        assert qd.submit_btn.text() == "提交中…" and all(not b.isEnabled() for b in bs)
        qd.mark_submit_failed("网络异常")
        assert qd.submit_btn.text() == "提交选择" and qd.submit_btn.isEnabled()
    finally:
        host.close()
        _pump_qt(app, 30)

# ------------------------------------------------------------------ usability audit regressions


def test_usability_ctrl_enter_steers_busy_turn_and_preserves_draft_on_failure(app, tmp_path, monkeypatch):
    """C-1：忙时 Ctrl+Enter（含小键盘 Key_Enter）走插话不进队列；未送达时输入草稿原样保留。"""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    win = _make_focus_panel(app, tmp_path)
    calls = []
    fail_next = {"on": False}

    class FakeTurn:
        harness_turn_id = "turn:steer-1"
        _closed = False

        def steer(self, text):
            calls.append(text)
            if fail_next["on"]:
                exc = RuntimeError("not_attached")
                exc.data = {"deliveryStatus": "undelivered"}
                raise exc
            return SimpleNamespace(receipt={"deliveryStatus": "accepted"})

    ctrl = win.controller
    monkeypatch.setattr(ctrl, "_active_turn", FakeTurn(), raising=False)
    try:
        # 1) 主键盘 Ctrl+Return 插话
        win.set_input_text("插一句补充约束")
        win.composer.edit.setFocus(Qt.FocusReason.MouseFocusReason)
        QTest.keyClick(win.composer.edit, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
        assert _pump_until_qt(app, lambda: len(calls) >= 1, timeout_s=4.0), f"Ctrl+Return 未触发插话：calls={calls}"
        assert _pump_until_qt(app, lambda: win.input_text() == "", timeout_s=4.0), (
            f"插话成功后输入框未清空：{win.input_text()!r} notice={win.state_text()!r}")
        assert ctrl.queue_count() == 0, "插话被错误塞进了排队队列"

        # 2) 在途插话慢回执期间用户输入新草稿：迟到的成功回执不许把新草稿抹掉
        import threading
        gate = threading.Event()
        entered = threading.Event()

        class SlowTurn:
            harness_turn_id = "turn:steer-slow"
            _closed = False
            def steer(self, text):
                calls.append(text)
                entered.set()
                gate.wait(3.0)
                return SimpleNamespace(receipt={"deliveryStatus": "accepted"})

        monkeypatch.setattr(ctrl, "_active_turn", SlowTurn(), raising=False)
        win.set_input_text("慢在途的第一句插话")
        win.composer.edit.setFocus(Qt.FocusReason.MouseFocusReason)
        QTest.keyClick(win.composer.edit, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
        assert entered.wait(2.0), "慢插话未在 2s 内进入 worker"
        # 用户在 RPC 未回时已经写下一句新草稿
        win.set_input_text("用户紧接着输入的新草稿")
        gate.set()
        assert _pump_until_qt(app, lambda: "已插进这一轮" in win.state_text(), timeout_s=3.0), f"慢插话成功回执未显示：{win.state_text()!r}"
        _pump_qt(app, 250)
        assert win.input_text() == "用户紧接着输入的新草稿", (
            f"在途插话迟到回执抹掉了用户新输入的草稿：{win.input_text()!r}")

        # 3) 小键盘 Ctrl+Key_Enter 同一动作
        monkeypatch.setattr(ctrl, "_active_turn", FakeTurn(), raising=False)
        win.set_input_text("小键盘插话第二句")
        win.composer.edit.setFocus(Qt.FocusReason.MouseFocusReason)
        QTest.keyClick(win.composer.edit, Qt.Key.Key_Enter, Qt.KeyboardModifier.ControlModifier)
        assert _pump_until_qt(app, lambda: len(calls) >= 3, timeout_s=4.0), "小键盘 Ctrl+Enter 没走插话"
        assert _pump_until_qt(app, lambda: win.input_text() == "", timeout_s=4.0)

        # 3) 引擎明确未送达（undelivered）：草稿保留，不许清空
        fail_next["on"] = True
        win.set_input_text("失败时必须保留的草稿")
        win.composer.edit.setFocus(Qt.FocusReason.MouseFocusReason)
        QTest.keyClick(win.composer.edit, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
        assert _pump_until_qt(app, lambda: len(calls) >= 4, timeout_s=4.0)
        _pump_qt(app, 200)
        assert win.input_text() == "失败时必须保留的草稿", (
            f"插话失败后草稿被丢：{win.input_text()!r}")
    finally:
        monkeypatch.setattr(ctrl, "_active_turn", None, raising=False)
        _close_focus_panel(app, win)


def test_usability_ctrl_enter_command_routes_and_never_queues(app, tmp_path, monkeypatch):
    """C-2：Ctrl+Enter 不许绕过命令分流（命令不插进当前回合也不进排队）。"""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    win = _make_focus_panel(app, tmp_path)
    calls = []

    class FakeTurn:
        harness_turn_id = "turn:steer-cmd"
        _closed = False
        def steer(self, text):
            calls.append(text)
            return SimpleNamespace(receipt={})

    monkeypatch.setattr(win.controller, "_active_turn", FakeTurn(), raising=False)
    try:
        win.set_input_text("/help")
        win.composer.edit.setFocus(Qt.FocusReason.MouseFocusReason)
        QTest.keyClick(win.composer.edit, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
        _pump_qt(app, 200)
        assert calls == [], f"Ctrl+Enter 把命令当成了插话：{calls}"
        assert win.controller.queue_count() == 0
    finally:
        monkeypatch.setattr(win.controller, "_active_turn", None, raising=False)
        _close_focus_panel(app, win)


def test_usability_stop_turn_restores_queued_messages_instead_of_auto_sending(app, tmp_path, monkeypatch):
    """S-1：用户按停止后，排队消息放回输入框，不自动开启下一回合；正常结束仍自动 drain。"""
    win = _make_focus_panel(app, tmp_path)
    ctrl = win.controller
    class _FakeTurn:
        harness_turn_id = "turn:stop-q"
    fake_turn = _FakeTurn()
    try:
        monkeypatch.setattr(ctrl, "_active_turn", fake_turn, raising=False)
        monkeypatch.setattr(ctrl, "_preparing", False, raising=False)
        win.set_input_text("")
        assert ctrl.send_user_message("排队的第一件事", []) == "queued"
        assert ctrl.send_user_message("排队的第二件事", []) == "queued"
        assert ctrl.queue_count() == 2

        auto_sent = []
        monkeypatch.setattr(ctrl, "send_user_message",
                            lambda text, files=None, **kw: auto_sent.append(text) or "started")
        # 模拟用户点了「停止」（stop_turn 只置状态并投递取消 RPC，这里不真正执行 worker）
        monkeypatch.setattr(ctrl, "submit_work", lambda fn, on_ok=None, on_err=None: 0)
        ctrl.stop_turn()
        ctrl._on_turn_terminal(fake_turn, SimpleNamespace(terminal_state="cancelled", summary="已取消"))
        _pump_qt(app, 50)

        assert auto_sent == [], f"用户按停止后仍自动发出了排队消息：{auto_sent}"
        body = win.input_text()
        assert "排队的第一件事" in body and "排队的第二件事" in body, (
            f"停止后排队消息既未自动执行也未放回输入框：{body!r}")
        assert ctrl.queue_count() == 0

        # 对照：正常完成（未按停止）仍按顺序自动派发队首
        monkeypatch.setattr(ctrl, "_active_turn", fake_turn, raising=False)
        monkeypatch.setattr(ctrl, "_stop_requested", False, raising=False)
        monkeypatch.setattr(ctrl, "_cancelling", False, raising=False)
        ctrl._queues[ctrl._session_id] = [("正常完成后的排队消息", [])]
        ctrl._on_turn_terminal(fake_turn, SimpleNamespace(terminal_state="completed", summary="已答复"))
        assert auto_sent == ["正常完成后的排队消息"], f"正常结束的队列派发被破坏：{auto_sent}"
    finally:
        ctrl._queues[ctrl._session_id] = []
        monkeypatch.setattr(ctrl, "_active_turn", None, raising=False)
        _close_focus_panel(app, win)


def test_usability_approval_receipt_reports_real_thirty_minute_scope(app):
    """A-1：allow 回执必须说清 30 分钟会话作用域（引擎 allow 即 30 分钟 grant，不能写「这一次」）。"""
    from PySide6.QtCore import QObject, Signal

    from pet.assistant.k32_ui.backend import K32BackendController

    class _Mini(QObject):
        approvalReceipt = Signal(str, bool)
        _on_approval_result = K32BackendController._on_approval_result

        def __init__(self):
            super().__init__()
            self._approvals_inflight = set()
            self._approval_submitting_flag = False

    mini = _Mini()
    got = []
    mini.approvalReceipt.connect(lambda text, ok: got.append((text, ok)))
    ok_res = SimpleNamespace(resolved=True, late=False, turn_ended=False, audit_only=False)
    mini._on_approval_result("r1", "allow", ok_res)
    assert got and got[-1][1] is True
    label = got[-1][0]
    assert "30 分钟" in label and "已允许这一次" not in label, f"回执谎报允许作用域：{label!r}"

    mini._on_approval_result("r2", "deny", ok_res)
    assert got[-1][1] is True and "拒绝" in got[-1][0]


def test_usability_composer_tab_moves_focus_out_of_input(app, tmp_path):
    """K-1：输入框按 Tab 必须把焦点交给链上的下一个真实控件，不能卡在自己的 viewport 上。"""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    win = _make_focus_panel(app, tmp_path)
    try:
        edit = win.composer.edit
        edit.setFocus(Qt.FocusReason.TabFocusReason)
        _pump_qt(app, 30)
        assert app.focusWidget() is edit
        QTest.keyClick(edit, Qt.Key.Key_Tab, Qt.KeyboardModifier.NoModifier)
        _pump_qt(app, 40)
        fw1 = app.focusWidget()
        assert fw1 is not None and fw1 is not edit, f"Tab 后焦点仍在输入框（含内部 viewport 打转）：{fw1}"
        QTest.keyClick(fw1, Qt.Key.Key_Tab, Qt.KeyboardModifier.NoModifier)
        _pump_qt(app, 40)
        fw2 = app.focusWidget()
        assert fw2 is not None and fw2 is not edit, f"第二次 Tab 又被拉回输入框：{fw2}"
    finally:
        _close_focus_panel(app, win)


def test_usability_exec_tool_trace_clean_command_and_output():
    """T-1：exec.run 显示完整可读命令，去掉 sha256/exit Some(N)/byte(s)/外部错误机器噪音。"""
    row = SimpleNamespace(
        operation_id="op-exec-1",
        tool_name="exec.run",
        target="C:/Windows/System32/cmd.exe",
        arguments_preview='{"program":"cmd","args":["/c","echo hello-tool-output"]}',
        summary="exit Some(7); stdout 0 byte(s), stderr 11 byte(s) captured (sha256 77f4000676ef); workspace: no file was added or changed",
        outcome="failed",
        state="committed",
        exit_code=7,
        truncated=False,
        error_text="外部错误",
        step_detail="外部错误",
        output_ref={},
    )
    spec = pres.tool_trace_spec(row, workspace="D:/ws")
    assert "echo hello-tool-output" in spec["command"], spec["command"]
    assert "cmd.exe" not in spec["command"] or spec["command"].startswith("cmd "), spec["command"]
    assert "echo hello-tool-output" in spec["target"], f"行标题只显示程序名看不出哪条命令：{spec['target']!r}"
    assert "退出码 7" in spec["meta"] and "外部错误" not in spec["meta"], spec["meta"]
    for noise in ("sha256", "Some(7)", "byte(s)", "workspace:", "原因：外部错误"):
        assert noise not in spec["output"], f"输出详情残留机器噪音 {noise!r}：{spec['output']!r}"
    assert "退出码 7" in spec["output"]

    # 安全告警段（残留后台进程被终止）不得随机器 sha256 一起被删掉
    warn_row = SimpleNamespace(**dict(row.__dict__,
        outcome="succeeded", exit_code=0, error_text="",
        summary="exit Some(0); stdout 19 byte(s), stderr 0 byte(s) captured (sha256 abc123); the command left 1 process(es) running after it exited, which was terminated; workspace: no file was added or changed"))
    warn_spec = pres.tool_trace_spec(warn_row, workspace="D:/ws")
    assert "process(es) running" in warn_spec["output"] and "sha256" not in warn_spec["output"], warn_spec["output"]
    # 成功回合同样不含 sha256/Some(0) 噪音
    ok_row = SimpleNamespace(**dict(row.__dict__,
        summary="exit Some(0); stdout 19 byte(s), stderr 0 byte(s) captured (sha256 e3aa2835c0cd); workspace: no file was added or changed",
        outcome="succeeded", exit_code=0, error_text="", step_detail=""))
    ok_spec = pres.tool_trace_spec(ok_row, workspace="D:/ws")
    for noise in ("sha256", "Some(0)", "byte(s)", "workspace:"):
        assert noise not in ok_spec["output"], f"成功输出残留机器噪音 {noise!r}：{ok_spec['output']!r}"

    # 无 arguments_preview 时回退 target 不崩
    bare = SimpleNamespace(**dict(row.__dict__, arguments_preview="", outcome="failed"))
    bare_spec = pres.tool_trace_spec(bare, workspace="D:/ws")
    assert bare_spec["command"] and bare_spec["output"]


def test_usability_switch_model_menu_initial_active_action_matches_current(app):
    """M-1：切换模型菜单打开时 activeAction 与视觉当前项一致，一次 Down 即移到下一个模型。"""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    from tests.test_ai_settings_panel import build

    window, _connection = build(app)
    try:
        # 确保当前连接至少有两个模型
        models = list(window.models())
        if len(models) < 2:
            assert window.add_model("extra-model-usability")
            app.processEvents()
            models = list(window.models())
        assert len(models) >= 2
        cur = window._in_use_model_id() or models[0]
        if cur not in models:
            cur = models[0]

        window._show_switch_model_menu()
        menu = window._switch_menu
        assert menu is not None
        try:
            active = menu.activeAction()
            assert active is not None and active.text() == cur, (
                f"菜单视觉当前项与 activeAction 不一致：active={active.text() if active else None} cur={cur}")
            before_idx = menu.actions().index(active)
            QTest.keyClick(menu, Qt.Key.Key_Down)
            app.processEvents()
            nxt = menu.activeAction()
            assert nxt is not None and nxt.text() != cur, (
                f"一次 Down 后 activeAction 仍在当前项：{nxt.text() if nxt else None}")
            assert menu.actions().index(nxt) != before_idx
        finally:
            menu.close()
            app.processEvents()
    finally:
        window.close()
        window.deleteLater()
        app.processEvents()

def test_usability_full_output_view_shows_text_not_raw_json_envelope():
    """T-2：点「读取完整输出」展示命令 stdout/stderr 文本，而不是 captureLimitBytes/sha256 JSON 信封。"""
    raw = json.dumps({
        "exitCode": 7, "outcome": "failed", "captureLimitBytes": 1048576,
        "preview": {"head": "ERR-TEXT", "note": "machine note"},
        "stdoutText": "OUT-LINE-1\n", "stderrText": "ERR-LINE-2\n",
        "stdout": {"sha256": "sha256:deadbeef"}, "stderr": {"sha256": "sha256:beef"},
    }, ensure_ascii=False)
    assert hasattr(pres, "format_tool_full_output"), "缺少 format_tool_full_output 纯格式化函数"
    fmt = pres.format_tool_full_output(raw)
    assert "OUT-LINE-1" in fmt and "ERR-LINE-2" in fmt, fmt
    for noise in ("captureLimitBytes", "sha256", '"preview"', "stdoutText", "stderrText"):
        assert noise not in fmt, f"完整输出视图残留 JSON 字段 {noise}: {fmt!r}"
    assert "退出码 7" in fmt
    # 非 exec JSON 与普通文本原样保留，不误伤结构化工具结果
    other = '{"foo": "bar", "n": 1}'
    assert pres.format_tool_full_output(other) == other
    assert pres.format_tool_full_output("plain text") == "plain text"

# ------------------------------------------------------------------ narrow rework regressions (4 items)


def test_rework_stop_queue_restores_files_and_preserves_user_new_attachments(app, tmp_path, monkeypatch):
    """返修 1：停止后排队消息的文字+附件全部回到当前输入区；不丢用户新加附件、不串会话、不带出合成提示词。"""
    from pet.assistant.k32_ui.backend import IMAGE_ONLY_PROMPT

    win = _make_focus_panel(app, tmp_path)
    ctrl = win.controller
    f_q1 = tmp_path / "queued-a.txt"
    f_q2 = tmp_path / "queued-only-file.txt"
    f_user = tmp_path / "user-added-later.txt"
    f_other = tmp_path / "other-session.txt"
    for f in (f_q1, f_q2, f_user, f_other):
        f.write_text("x", encoding="utf-8")

    class FakeTurn:
        harness_turn_id = "turn:stop-files"

    fake_turn = FakeTurn()
    try:
        monkeypatch.setattr(ctrl, "_active_turn", fake_turn, raising=False)
        monkeypatch.setattr(ctrl, "_preparing", False, raising=False)
        win.set_input_text("用户原有草稿")
        win.composer.add_attachment(str(f_user))  # 排队后、停止前用户又手动加的附件
        assert str(f_user) in win.composer.attachment_paths

        assert ctrl.send_user_message("排队带附件文字", [str(f_q1)]) == "queued"
        assert ctrl.send_user_message("", [str(f_q2)]) == "queued"  # 纯附件队列消息（原文本为空）

        auto_sent = []
        monkeypatch.setattr(ctrl, "send_user_message",
                            lambda text, files=None, **kw: auto_sent.append(text) or "started")
        monkeypatch.setattr(ctrl, "submit_work", lambda fn, on_ok=None, on_err=None: 0)
        # 另一会话也有队列：不许混进当前输入框
        other_sid = "session:other-unrelated"
        ctrl._queues[other_sid] = [("别的会话队列消息", [str(f_other)])]

        ctrl.stop_turn()
        ctrl._on_turn_terminal(fake_turn, SimpleNamespace(terminal_state="cancelled", summary="已取消"))
        _pump_qt(app, 50)

        assert auto_sent == []
        body = win.input_text()
        atts = win.composer.attachment_paths
        assert "排队带附件文字" in body and "用户原有草稿" in body
        assert IMAGE_ONLY_PROMPT not in body, f"纯附件队列的合成模型提示词混进了输入框：{body!r}"
        assert str(f_q1) in atts, f"排队文字消息的附件丢失：{atts}"
        assert str(f_q2) in atts, f"纯附件队列消息的附件丢失：{atts}"
        assert str(f_user) in atts, f"用户后来新加的附件被清掉了：{atts}"
        assert "别的会话队列消息" not in body and str(f_other) not in atts, "其它会话队列串进了当前输入框"
        assert win.composer.attach_host.isVisibleTo(win.composer), "附件芯片区未显示"

        # clear_queue（取消排队按钮路径）同样保留文字与附件
        ctrl._queues[ctrl._session_id] = [("取消排队带回文件", [str(f_q1)])]
        win.set_input_text("")
        win.composer.attachment_paths.clear()
        ctrl.clear_queue()
        _pump_qt(app, 30)
        assert "取消排队带回文件" in win.input_text() and str(f_q1) in win.composer.attachment_paths
    finally:
        ctrl._queues.clear()
        monkeypatch.setattr(ctrl, "_active_turn", None, raising=False)
        _close_focus_panel(app, win)


def test_rework_approval_receipt_remains_visible_after_turn_end(app, tmp_path, monkeypatch):
    """返修 2：回合很快结束时，30 分钟作用域回执卡仍真实可见（isVisibleTo），到期消散后才隐藏。"""
    win = _make_focus_panel(app, tmp_path)
    monkeypatch.setattr(win.controller, "undo_active_restore_pending", lambda: False)
    monkeypatch.setattr(win.controller, "answer_approval", lambda rid, decision: None)
    dock = win.approval_dock
    scope_text = "已允许：本次会话内 30 分钟，同一工具、同一条目标不再询问"
    try:
        _present_focus_approval(win, "rid-receipt-hold")
        win._on_approval_decided("remember")
        win._on_approval_receipt(scope_text, True)
        # 回合立刻终态（脚本/快命令场景）
        win._on_turn_finished(object(), win.controller._session_id, "completed")
        _pump_qt(app, 80)
        assert win._approval_active is False
        assert dock.isVisibleTo(win), "回合结束后回执卡整卡被隐藏（属性文字在但用户看不到）"
        assert dock.receipt.isVisibleTo(win) and dock.receipt_lab.isVisibleTo(win), "回执行对用户不可见"
        assert dock.receipt_lab.text() == scope_text
        assert win.decision_axis.isVisibleTo(win)

        # 可读窗口到期后干净收起，不占决策坞空间
        win._expire_approval_receipt_hold()
        _pump_qt(app, 40)
        assert dock.isHidden() and not dock.isVisibleTo(win)
        assert not win.decision_axis.isVisibleTo(win)

        # 回执展示期间又来了新审批：新审批正常显示，旧回执到期计时不会误藏新卡
        _present_focus_approval(win, "rid-receipt-hold-2")
        win._on_approval_decided("remember")
        win._on_approval_receipt(scope_text, True)
        _present_focus_approval(win, "rid-next-approval")
        _pump_qt(app, 30)
        assert dock.pending.isVisibleTo(win) and not dock.receipt.isVisibleTo(win)
        win._expire_approval_receipt_hold()
        assert dock.isVisibleTo(win) and dock.pending.isVisibleTo(win), "旧回执消散误藏了新审批卡"
    finally:
        _close_focus_panel(app, win)


def test_rework_model_status_slot_stable_and_no_duplicate_busy_status(app):
    """返修 3：status 出现后真实 4.5s 自动隐藏仍 isVisible()==False，但父布局与下方块零位移；busy 不重复写状态行。"""
    import threading

    from PySide6.QtCore import QPoint, Qt

    from pet.assistant.ai_settings_client import ProbeResult
    from tests.test_ai_settings_panel import build

    release = threading.Event()
    entered = threading.Event()

    def slow_ok_probe(target):
        entered.set()
        release.wait(5.0)
        return ProbeResult(ok=True, kind="list_only", message="ok", models=["m-usability"])

    window, _connection = build(app, probe=slow_ok_probe)
    try:
        window.show()
        app.processEvents()
        _pump_qt(app, 120)
        mo = window.model_overview
        ml = window.model_list

        def y_in_win(w):
            return w.mapTo(window, QPoint(0, 0)).y()

        window.status.setText("已更新：默认模型已切换", tone="ok")
        app.processEvents()
        _pump_qt(app, 120)
        y_ov_before = y_in_win(mo)
        y_ml_before = y_in_win(ml)
        fb_h_before = window.feedback_bar.height()
        assert window.status.isVisible(), "状态行设置文本后应可见"

        # 真实等待 4.5s 自动消散定时器触发（不改定时器间隔、不改产品超时）
        assert _pump_until_qt(app, lambda: not window.status.isVisible(), timeout_s=7.0), (
            "4.5s 后 status 未自动隐藏（应保持 isVisible()==False 语义）")
        app.processEvents()
        _pump_qt(app, 80)
        assert y_in_win(mo) == y_ov_before and y_in_win(ml) == y_ml_before, (
            f"status 自动隐藏后下方布局位移：ov {y_ov_before}->{y_in_win(mo)}, ml {y_ml_before}->{y_in_win(ml)}")
        assert window.feedback_bar.height() == fb_h_before, (
            f"status 隐藏后 feedback_bar 高度变化：{fb_h_before} -> {window.feedback_bar.height()}")

        # Busy 阶段：按钮显示测试中，状态行不重复写「测试中…」，下方仍不位移
        window.test_button.click()
        assert _pump_until_qt(app, lambda: window._probe_thread is not None and entered.is_set(), timeout_s=3.0)
        busy_status_txt = window.status.text()
        assert busy_status_txt != "测试中…" and busy_status_txt != "获取中…", (
            f"按钮 busy 时状态行重复显示 busy 文案：{busy_status_txt!r}")
        assert y_in_win(mo) == y_ov_before, "开始探测 busy 时 model_overview 发生位移"

        release.set()
        assert _pump_until_qt(app, lambda: window._probe_thread is None and window.status.text() != "", timeout_s=6.0), (
            "异步探测结果回执未落到状态行（异步结果丢失）")
        _pump_qt(app, 80)
        assert window.status.isVisible() and window.status.text(), "最终回执状态行未显示"
        assert y_in_win(mo) == y_ov_before, f"回执显示后 model_overview 仍位移到 {y_in_win(mo)}"
    finally:
        release.set()
        try:
            from pet.assistant.ai_settings import shutdown_live_probes
            shutdown_live_probes(5000)
        except Exception:
            pass
        window.close()
        window.deleteLater()
        app.processEvents()


def test_rework_model_row_meta_inline_positive_only_and_reason_in_tooltip(app):
    """返修 4：行内只写上下文与已声明正向能力；未声明/不支持/不可删原因移到 tooltip 等非主阅读位置。"""
    from pet.assistant import model_caps, settings_copy
    from pet.assistant import model_list as ml
    from tests.test_ai_settings_panel import build

    facts = {
        model_caps.CONTEXT_WINDOW_KEY: {"value": 131072, "source": "provider"},
        model_caps.IMAGE_KEY: {"state": "unsupported", "source": "provider"},
        model_caps.TOOL_KEY: {"state": "supported", "source": "provider"},
        # THINKING 未声明：不应以任何形式出现在行内
    }
    inline_in_use = ml.meta_text(facts, in_use=True)
    inline_other = ml.meta_text(facts, in_use=False)
    for s in (inline_in_use, inline_other):
        assert "131" in s, f"行内丢了上下文：{s!r}"
        assert settings_copy.MODEL_MODELS_CAP_TOOL[0] in s, f"行内丢了已声明正向能力（工具）：{s!r}"
        assert settings_copy.MODEL_MODELS_CAP_IMAGE[1] not in s, f"行内堆了『不能看图』否定句：{s!r}"
        assert settings_copy.MODEL_MODELS_CAP_IMAGE[0] not in s, f"不支持的能力不能冒充正向能力：{s!r}"
        assert settings_copy.MODEL_MODELS_CANNOT_DELETE not in s, f"行内堆了『在用模型不能删除』：{s!r}"
        assert "未声明" not in s and "不支持" not in s, f"行内混入未声明/不支持字样：{s!r}"

    from pet.assistant.model_list import ModelRow
    in_use_row = ModelRow(0, "m-in-use", facts, in_use=True)
    try:
        assert in_use_row.meta_label.text() == inline_in_use
        tips = " ".join([in_use_row.toolTip(), in_use_row.meta_label.toolTip(), in_use_row.badge.toolTip()])
        assert settings_copy.MODEL_MODELS_CANNOT_DELETE in tips, f"在用行不可删原因未出现在 tooltip：{tips!r}"
        detail_tips = in_use_row.meta_label.toolTip()
        full_desc = in_use_row.accessibleDescription()
        assert settings_copy.MODEL_MODELS_CAP_IMAGE[1] in detail_tips or settings_copy.MODEL_MODELS_CAP_IMAGE[1] in full_desc
        assert settings_copy.MODEL_MODELS_CAP_TOOL[1] not in in_use_row.meta_label.text()
    finally:
        in_use_row.close()
        in_use_row.deleteLater()
        app.processEvents()
