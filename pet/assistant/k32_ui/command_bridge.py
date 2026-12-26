"""全量命令面板接线：候选来自生产 BUILTIN_SPECS，执行落到真实后端服务。"""

from __future__ import annotations

from pathlib import Path

from .. import commands as commands_mod
from .. import command_center as cc_mod
from .. import plan_mode as plan_mode_mod


def bind_commands(panel) -> None:
    c = panel.commands

    def cmd_new(call):
        return panel._new_session_command_text()

    def cmd_clear(call):
        panel._new_session_action()
        return "已清空当前对话视图并开启新会话；此前的会话保留在会话库"

    def cmd_history(call):
        panel.open_library()
        return "已打开会话库"

    def cmd_settings(call):
        arg = str(getattr(call, "argument", "") or "").strip()
        tab = "models"
        if arg in ("记忆", "memory"):
            tab = "memory"
        elif arg in ("鱼群", "fish"):
            tab = "fish"
        elif arg in ("偏好", "exec", "对话偏好"):
            tab = "exec"
        elif arg in ("高级", "advanced"):
            tab = "advanced"
        panel.show_page(panel.PAGE_SETTINGS, settings_tab=tab)
        return "已打开助手设置"

    def cmd_task(call):
        panel.show_page(panel.PAGE_TASKS)
        return "已打开任务记录"

    def cmd_attach(call):
        arg = str(getattr(call, "argument", "") or "").strip()
        if arg:
            panel.composer.add_attachment(arg)
            return f"已加入附件：{Path(arg).name}（发送前由引擎核对文件）"
        panel.composer.pick_attachment()
        return "已打开文件选择窗口"

    def cmd_stop(call):
        was = panel.controller.is_busy()
        panel.controller.stop_turn()
        return "已发送停止请求，等待回合终态" if was else "当前没有正在运行的回合"

    def cmd_retry(call):
        if panel.controller.is_busy():
            return "这一轮还在运行，结束后再重试"
        last_prompt = panel._last_user_prompt()
        if not last_prompt:
            return "还没有可以重发的用户消息"
        panel.controller.send_user_message(last_prompt, [])
        return "已重新提交上一条用户消息"

    def cmd_model(call):
        arg = str(getattr(call, "argument", "") or "").strip()
        if arg:
            panel.controller.switch_model(arg)
            return f"已提交模型切换请求：{arg}（结果见状态提示）"
        panel.open_model_menu()
        return "请选择要使用的模型"

    def cmd_undo(call):
        panel.controller.undo_precheck()
        return "正在核对上一轮的撤回记录…"

    def cmd_plan(call):
        if panel.controller.is_busy():
            return "这一轮还在运行，结束后再切计划模式"
        sid = panel.controller._session_id
        state = plan_mode_mod.state_of(panel.config, sid)
        try:
            if state in (plan_mode_mod.STATE_OFF, plan_mode_mod.STATE_UNREADABLE):
                plan_mode_mod.enter(panel.config, sid)
                panel._sync_plan_chip()
                return "已进入计划模式：下一轮先调研给方案，批准前不写文件、不执行命令"
            plan_mode_mod.leave(panel.config, sid)
            panel._sync_plan_chip()
            return "已退出计划模式：工具回到执行档权限"
        except Exception as exc:
            return f"计划模式切换失败：{exc}"

    def cmd_remember(call):
        panel.show_page(panel.PAGE_SETTINGS, settings_tab="memory")
        return "已打开真实「记忆」设置页，可在页内新增（未自动改写记忆库）"

    def cmd_workspace(call):
        chosen = panel.open_workspace_dialog()
        if chosen:
            return f"正在切换到工作区：{Path(chosen).name or chosen}"
        return "未更改工作区"

    def cmd_effort(call):
        arg = str(getattr(call, "argument", "") or "").strip()
        return cc_mod.command_effort(panel, arg)

    def cmd_mode(call):
        from ..harness_session import EXEC_TIER_LABELS, exec_tier

        arg = str(getattr(call, "argument", "") or "").strip()
        aliases = {
            "只读": "read-only", "read-only": "read-only",
            "工作区内": "workspace", "workspace": "workspace",
            "完全开放": "host-auto", "host-auto": "host-auto", "开放": "host-auto",
        }
        if not arg:
            cur = exec_tier(panel.config)
            return f"当前执行档：{EXEC_TIER_LABELS.get(cur, cur)}（可切换：只读 / 工作区内 / 完全开放）"
        tier = aliases.get(arg)
        if tier is None:
            return f"不认识的执行档「{arg}」；可选：只读 / 工作区内 / 完全开放"
        panel.controller.set_execution_tier(tier)
        return f"正在写入执行档「{arg}」…"

    def cmd_compact(call):
        panel.controller.compact_context()
        return "已提交压缩请求（真实结果见状态提示）"

    def cmd_btw(call):
        arg = str(getattr(call, "argument", "") or "").strip()
        if not arg:
            return "用法：/btw 问题 —— 旁路只读提问，不打断主任务、不进主会话历史"
        ok = panel.controller.ask_side_question(arg)
        return "已交给真实旁路只读会话（结果异步回到旁路面板）" if ok else "旁路请求未能启动（原因见状态提示）"

    def cmd_resume(call):
        arg = str(getattr(call, "argument", "") or "").strip()
        panel.open_library()
        if arg:
            panel.session_library.search.setText(arg)
        return "请在会话库中选择要恢复的会话"

    def cmd_help(call):
        panel._preserve_command_input = True
        panel.composer.edit.setPlainText("/")
        panel.palette.open_with("/")
        panel._position_overlays()
        return f"共 {panel.palette.total_matched} 条命令已展开（↑↓ 选择，Enter 执行或补全）"

    def cmd_locale(call):
        return cc_mod.command_locale(str(getattr(call, "argument", "") or ""))

    def cmd_unavailable(call):
        return commands_mod.RUNTIME_DISABLED_REASON

    handlers = {
        "new": cmd_new, "clear": cmd_clear, "history": cmd_history, "settings": cmd_settings,
        "task": cmd_task, "attach": cmd_attach, "stop": cmd_stop, "retry": cmd_retry,
        "model": cmd_model, "undo": cmd_undo, "plan": cmd_plan, "remember": cmd_remember,
        "workspace": cmd_workspace, "effort": cmd_effort, "mode": cmd_mode,
        "compact": cmd_compact, "btw": cmd_btw, "help": cmd_help, "locale": cmd_locale,
        "resume": cmd_resume,
        "expert": cmd_unavailable, "workflow": cmd_unavailable,
    }
    for name, fn in handlers.items():
        if c.get(name) is not None:
            c.bind(name, fn)


def precheck_command(panel, parsed) -> str:
    name = parsed.name if parsed.is_known else ""
    if name == "clear" and panel.controller.is_busy():
        return "这一轮还在运行：先停止或等它结束，才能清空当前视图"
    if name == "undo" and panel.controller.is_busy():
        return "这一轮还在运行，结束后再撤回文件改动"
    if name == "compact" and panel.controller.is_busy():
        return "这一轮还在运行，结束后再压缩上下文"
    return ""


def handle_command_text(panel, text: str, confirm_destructive: bool = False) -> bool:
    text = str(text or "")
    parsed = panel.commands.parse(text)
    if not parsed.is_command:
        return False
    panel.palette.hide()

    if parsed.name == "btw" and not str(parsed.argument or "").strip():
        if panel.side_question_ui.panel.isHidden() and panel.side_question_ui.has_cached_history():
            panel.side_question_ui.restore()
            panel.composer.edit.clear()
            panel.composer.adjust_height()
            panel._show_notice("已从本地缓存展开旁路面板（未调用模型）", False)
            return True

    editor_before = panel.composer.input_text()
    owns_input = (not editor_before) or editor_before.startswith(("/", "／")) or editor_before == text
    reason = precheck_command(panel, parsed)
    if reason:
        if owns_input:
            _set_command_input(panel, parsed.text)
        panel._show_notice(reason, True)
        panel.composer.show_notice(reason, warn=True)
        return True

    panel._preserve_command_input = False
    outcome = panel.commands.invoke(
        parsed, confirm_destructive=confirm_destructive,
        state=commands_mod.CommandState(busy=panel.controller.is_busy()),
    )
    if outcome.status == commands_mod.STATUS_NEEDS_CONFIRM and not confirm_destructive:
        if owns_input:
            _set_command_input(panel, "")
        panel.confirm_strip.present(
            outcome.message or "确认执行这条命令？",
            lambda p=parsed: _run_confirmed_command(panel, p),
            confirm_text="确认执行",
            on_cancel=lambda: panel._show_notice("没有执行，输入保持原样", False),
        )
        panel._sync_decision_visibility()
        return True

    _apply_command_outcome(panel, outcome, owns_input)
    return True


def _run_confirmed_command(panel, parsed):
    panel.confirm_strip.reset()
    panel._sync_decision_visibility()
    outcome = panel.commands.invoke(
        parsed, confirm_destructive=True,
        state=commands_mod.CommandState(busy=panel.controller.is_busy()),
    )
    _apply_command_outcome(panel, outcome, True)


def _apply_command_outcome(panel, outcome, owns_input: bool):
    if outcome.status == commands_mod.STATUS_EXECUTED:
        if owns_input and not panel._preserve_command_input:
            _set_command_input(panel, "")
        message = (
            outcome.value if isinstance(outcome.value, str) and outcome.value.strip()
            else (outcome.message or "已执行")
        )
        panel.composer.show_notice(message, warn=False)
        panel._schedule_notice_clear(message)
        return
    if owns_input:
        _set_command_input(panel, outcome.text)
    if outcome.status == commands_mod.STATUS_INCOMPLETE:
        panel._palette_muted_for = ""
        panel.palette.open_with(outcome.text or "/")
        panel._position_overlays()
        panel.composer.show_notice("挑一条命令：↑↓ 选择，Tab 补全，Enter 执行，Esc 关闭", warn=False)
        return
    panel.palette.hide()
    panel.composer.show_notice(outcome.message or str(outcome.value or "") or "命令未执行", warn=True)


def _set_command_input(panel, text: str):
    panel._palette_muted_for = str(text or "")
    panel._restoring_draft = True
    try:
        panel.composer.edit.setPlainText(str(text or ""))
    finally:
        panel._restoring_draft = False
    panel.composer.adjust_height()
