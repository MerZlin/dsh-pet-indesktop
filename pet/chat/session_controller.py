from __future__ import annotations

import logging
import uuid
import weakref
from collections.abc import Iterable

from ..window_alerts import quiet_suppressed
from . import memory_binding
from .compaction import guard_status_for, uncovered_messages
from .memory_extract import schedule_extraction
from .memory import ChatMemory, MemoryPayload, memory_payload, parse_remember_command, reject_notice
from .models import ChatMessage, resolve_provider_key_soft
from .prompt import roleplay_inputs
from .reply_delivery import ReplyDelivery


class SessionController:
    """Owns the conversation and turn state for one window, regardless of skin."""

    def __init__(self, host, character_id: str) -> None:
        self._host_ref = weakref.ref(host)
        self._host = weakref.proxy(host)
        self.character_id = str(character_id)
        self.active_request_id: str | None = None
        self._reply_write = None
        self._settling = False
        self._reset_turn()
        self.session = self.get_session()

    @property
    def session_id(self) -> str:
        return self.session.session_id

    @property
    def reply_pending(self) -> bool:
        return self._settling or self._host.service.request_terminal_pending(self.active_request_id)

    def _can_generate(self) -> bool:
        return self.active_request_id is None and not self._host.service.busy

    def _reset_turn(self) -> None:
        self._turn_user_id = ""
        self._last_user_text = ""
        self._last_user_spoken: str | None = None
        self._last_user_images = None

    def get_session(self):
        host = self._host
        # 只整份加载最近一条（元信息排的序）：首开不再全量反序列化该角色所有会话。
        session = host.store.latest(self.character_id)
        return session if session is not None else self.create_session()

    def create_session(self):
        host = self._host
        session = host.store.create(
            self.character_id,
            host.settings.active_provider,
            host.prompt_builder.effective_system_prompt(host.settings, self.character_id),
        )
        host.store.save(session)
        return session

    def _replace_session(self, session, *, stopped=False) -> None:
        if not stopped:
            self.stop_active(discard=True)
        self._host._reset()
        self._reset_turn()
        self.session = session
        self._host._load()

    def new_session(self) -> None:
        self._replace_session(self.create_session())
        self.refresh_sessions()

    def select_session(self, session_id: str) -> None:
        if not session_id or session_id == self.session_id:
            return
        session = self._host.store.load(session_id, self.character_id)
        if session is not None:
            self._replace_session(session)
        self.refresh_sessions()

    def switch_character(self, character_id: str) -> None:
        host = self._host
        if not character_id or character_id == self.character_id:
            return
        self.character_id = str(character_id)
        host._apply_character_theme()
        self._replace_session(self.get_session())
        self.refresh_sessions()
        host._style()

    def append_look_sync(self, user_text: str, reply: str) -> bool:
        host = self._host
        if not self._can_generate():
            return False
        synced, _absorbed, accepted = host.store.append_messages_with_status(
            self.session, [ChatMessage("user", user_text), ChatMessage("assistant", reply)],
            isolate_corrupt=False,
        )
        if not accepted:
            self._settle_unavailable_current()
            return False
        self.session = synced
        if host._is_session_visible():
            host._load()
            self.refresh_sessions()
            host._bottom()
        return True

    def refresh_sessions(self, *, stopped=False, missing_id=None) -> None:
        host = self._host
        sessions = host.store.list_meta(self.character_id)
        if missing_id is not None:
            sessions = [meta for meta in sessions if meta.session_id != missing_id]
        host._order_session_rows(sessions)
        if not any(meta.session_id == self.session_id for meta in sessions):
            session = None
            for meta in sessions:
                session = host.store.load(meta.session_id, self.character_id)
                if session is not None:
                    break
            if session is None:
                session = self.create_session()
                sessions.insert(0, session)
            self._replace_session(session, stopped=stopped)
        host._project_sessions(sessions)

    def apply_compaction(self, session_id: str, summary: dict, updated_at: str) -> None:
        if self.session_id == session_id:
            self.session.summary = dict(summary or {})
            if updated_at and str(updated_at) > str(self.session.updated_at):
                self.session.updated_at = str(updated_at)

    def update_session_labels(self, session_ids, *, title=None, toggle_pin=False, pin=False) -> None:
        for session_id in session_ids:
            session = self._host.store.update_session_labels(
                session_id, self.character_id, title=title, toggle_pin=toggle_pin, pin=pin)
            if session is not None and session_id == self.session_id:
                self.session.custom_title = session.custom_title
                self.session.pinned = session.pinned

    def chat_memory(self) -> ChatMemory:
        return ChatMemory(
            self._memory_path(),
            service=memory_binding.current(),
            persona_id=memory_binding.persona_scope(self.character_id),
        )

    def memory_injection(self) -> MemoryPayload:
        host = self._host
        return memory_payload(
            host._chat_memory(),
            bool(host.config.get("chat_memory_enabled", True)),
        )

    def turn_user_index(self) -> int | None:
        messages = self.session.messages
        if self._turn_user_id:
            for index in range(len(messages) - 1, -1, -1):
                if messages[index].message_id == self._turn_user_id:
                    return index
        for index in range(len(messages) - 1, -1, -1):
            if messages[index].role == "user":
                return index
        return None

    def show_system_notice(self, title: str, message: str, *, on_click=None) -> None:
        host = self._host
        if (host._system_notifier is None
                or not bool(host.config.get("system_notifications_enabled", True))
                or host._is_session_active()
                or quiet_suppressed(host.config)):
            return
        try:
            host._system_notifier(title, message, on_click=on_click or host._focus_chat)
        except Exception:
            logging.getLogger(host.__class__.__module__).exception("系统通知发送失败")

    def _memory_path(self):
        host = self._host
        return host.store.root / self.character_id / "memory.json"

    def schedule_memory_extract(self, user_text: str, reply_text: str, provider, provider_config) -> None:
        schedule_extraction(
            config=self._host.config, memory_path=self._memory_path(),
            user_text=user_text, reply_text=reply_text,
            provider=provider, provider_config=provider_config)

    def accepts_request(self, request_id: str) -> bool:
        return bool(request_id and request_id == self.active_request_id)

    def _accepts_terminal(self, request_id: str) -> bool:
        if not self.accepts_request(request_id):
            return False
        session, _status = self._host.store.read_session(self.session_id, self.character_id)
        return session is not None

    def begin_reply_settlement(self, request_id: str) -> bool:
        if not self.accepts_request(request_id) or self._settling:
            return False
        self._settling = True
        return True

    @staticmethod
    def looks_like_authorization_error(text: str) -> bool:
        lowered = str(text or "").lower()
        return any(
            token in lowered
            for token in ("401", "403", "unauthorized", "authentication", "api key",
                          "认证失败", "未授权", "授权")
        )

    def stop_active(self, *, discard: bool = False) -> None:
        host = self._host
        was_active = self.active_request_id is not None
        if discard:
            host.service.invalidate_current_request()
            self.active_request_id = None
            self._settling = False
            if self._reply_write is not None:
                self._reply_write.cancel()
                self._reply_write = None
        if was_active or host.service.busy:
            host.service.stop()

    def close(self) -> None:
        self.stop_active(discard=True)
        self._host._reset()

    def _settle_unavailable_current(self, *, stopped=False) -> None:
        _snapshot, status = self._host.store.read_session(self.session_id, self.character_id)
        self._settle_unavailable(status, stopped=stopped)

    def _settle_unavailable(self, status: str, *, stopped=False) -> None:
        host = self._host
        if not stopped:
            self.stop_active(discard=True)
        if status == "missing":
            self.refresh_sessions(stopped=True, missing_id=self.session_id)
            host._show_session_issue("当前会话已不存在，已切换会话。")
        else:
            snapshot, _status = host.store.read_session(self.session_id, self.character_id)
            if snapshot is not None:
                self.session = snapshot
            host._reset()
            host._load()
            host._show_session_issue("无法读取或保存当前会话，未写入本次内容。")

    def delete_sessions(self, session_ids: Iterable[str]) -> bool:
        host = self._host
        character_id = self.character_id
        current_id = self.session_id
        targets = []
        current_status = None
        skipped_unreadable = False
        for session_id in dict.fromkeys(str(value) for value in session_ids):
            target, status = host.store.read_session(session_id, character_id)
            if target is not None:
                targets.append(session_id)
            elif session_id == current_id:
                current_status = status
            elif status == "unreadable":
                skipped_unreadable = True
        if not targets:
            if current_status is not None:
                self._settle_unavailable(current_status)
            elif skipped_unreadable:
                host._show_session_issue("有会话无法读取，未执行删除。")
            return False
        if not host._confirm_session_deletion(len(targets)) or character_id != self.character_id:
            return False

        if current_id != self.session_id:
            current_status = None
            current_id = self.session_id
        deleting_current = current_id in targets
        if deleting_current:
            self.stop_active(discard=True)
        deleted = False
        deleted_current = False
        for session_id in targets:
            accepted, status = host.store.delete_if_readable(session_id, character_id)
            deleted = deleted or accepted
            if session_id == current_id:
                deleted_current = accepted
                current_status = status
            elif status == "unreadable":
                skipped_unreadable = True
        if deleted:
            host._after_session_deletion()
        if current_status in {"missing", "unreadable"}:
            self._settle_unavailable(current_status, stopped=deleting_current)
        else:
            self.refresh_sessions(stopped=deleting_current, missing_id=current_id if deleted_current else None)
            if deleting_current and self.session_id == current_id:
                host._reset()
                host._load()
                host._show_session_issue("未能删除当前会话。")
        if skipped_unreadable:
            host._show_session_issue("有会话无法读取，未删除这些会话。")
        return deleted

    def clear_session(self) -> None:
        host = self._host
        session_id = self.session_id
        if not host._confirm_clear_current_session() or session_id != self.session_id:
            return
        self.stop_active(discard=True)
        cleared = host.store.clear(self.session)
        if cleared is None:
            self._settle_unavailable_current(stopped=True)
            return
        self.session = cleared
        self._reset_turn()
        host._clear_message_rows()
        host._set_empty_state(True)
        self.refresh_sessions()
        host._reset()

    def send_message(self) -> None:
        host = self._host
        if self.reply_pending:
            return
        if self.active_request_id is not None:
            if host.service.busy:
                self.stop_active()
            return
        if host.service.busy:
            self.stop_active()
            return
        text = host._input_text()
        if not text and not host._has_send_attachments():
            return
        remember = parse_remember_command(text)
        if remember is not None:
            host._clear_remember_input()
            self.handle_remember_command(text, remember)
            host._after_remember_command()
            return
        host._send_input(text)

    def commit_user_message(self, display_text: str, request_text: str) -> bool:
        message = ChatMessage("user", display_text)
        if not self._append_messages([message]):
            return False
        self._last_user_text = request_text
        self._turn_user_id = message.message_id
        return True

    def _append_messages(self, messages) -> bool:
        host = self._host
        if not self._can_generate():
            return False
        session_id = self.session_id
        synced, absorbed, accepted = host.store.append_messages_with_status(
            self.session, messages, isolate_corrupt=False)
        if not accepted:
            self._settle_unavailable_current()
            return False
        self.session = synced
        if absorbed:
            host._load()
            self.refresh_sessions()
        else:
            for message in messages:
                host._add(message.role, message.content)
        return self.session_id == session_id

    def retry_last(self) -> None:
        host = self._host
        if not self._can_generate():
            return
        anchor_index = self.turn_user_index()
        if anchor_index is None:
            return
        anchor = self.session.messages[anchor_index]
        self._turn_user_id = anchor.message_id
        text = self._last_user_text or anchor.content
        if not text:
            return
        host._discard_failed_reply()
        host._begin_generation(
            text, image_payloads=self._last_user_images, spoken_text=self._last_user_spoken)

    def handle_remember_command(self, display_text: str, command: str) -> None:
        host = self._host
        if command:
            store = host._chat_memory()
            result = store.add(command)
            if result is None:
                reply = reject_notice(
                    store.last_reject,
                    fallback="这条我没存下来（记忆文件正被占用），稍后再试一次？")
            else:
                _entry, created = result
                reply = f"好，我记住了：{command}" if created else f"这条我本来就记得：{command}"
        else:
            reply = "要记点什么？在「记住：」后面写上内容，比如「记住：我不吃辣」。"
        self._append_messages([ChatMessage("user", display_text), ChatMessage("assistant", reply)])

    def memory_pin_notice(self, text: str) -> str:
        store = self._host._chat_memory()
        result = store.add(text, source="manual")
        if result is None:
            return reject_notice(store.last_reject, fallback="这条没钉上（记忆文件正被占用），稍后再试")
        _entry, created = result
        return "已钉为记忆" if created else "这条已在记忆里"

    def generate(self, text: str, *, image_payloads=None, spoken_text: str | None = None) -> None:
        if not self._can_generate():
            return
        host = self._host
        host._before_generation()
        prepared = self._prepare_generation()
        if prepared is None:
            return
        config, roleplay_on, roleplay_state = prepared
        summary = host._generation_summary()
        history, turn_id = self._turn_history()
        config.agent = None
        host._set_generation_input(config, spoken_text)
        extra = {}
        if summary is not None:
            _enabled, _data, block, covered = summary
            history = uncovered_messages(history, covered)
            extra["summary_text"] = block
        messages = self._prompt_messages(history, text, roleplay_state=roleplay_state, turn_id=turn_id, **extra)
        if image_payloads:
            messages[-1]["content"] = [{"type": "text", "text": text}, *image_payloads]
        self._last_user_images = image_payloads
        self._last_user_spoken = spoken_text
        self._submit(messages, config)
        host._after_generation_submit(config, roleplay_on, summary)

    def _prepare_generation(self):
        host = self._host
        roleplay_on, scene, cast = roleplay_inputs(host.config)
        fresh, status = host.store.prepare_turn(
            self.session, self._turn_user_id or None, roleplay=(scene, cast) if roleplay_on else None)
        if status != "readable":
            self._settle_unavailable(status)
            return None
        messages_changed = self.session.messages != fresh.messages
        self.session = fresh
        roleplay_state = fresh.roleplay if roleplay_on else {}
        if messages_changed:
            host._load()
        host._mount_pending_reply()
        config = host.settings.active_config
        # 凭据后端不可用时按空 key 交给实际 provider（免鉴权端点照常完成，
        # 需要 key 的由正常失败路径呈现），可恢复原因走输入区提示栏。
        problem = resolve_provider_key_soft(host.config, config)
        if problem:
            host._show_memory_pin_notice(problem)
        return config, roleplay_on, roleplay_state

    def _prompt_messages(self, history, text, *, roleplay_state, turn_id, **extra):
        host = self._host
        return host.prompt_builder.build_messages(
            host.settings, self.character_id, history, text,
            memory_payload=host._memory_injection(),
            roleplay_enabled=bool(host.config.get("roleplay_enabled", False)),
            roleplay_scene=str(host.config.get("roleplay_scene", "") or ""),
            roleplay_cast=str(host.config.get("roleplay_cast", "") or ""),
            roleplay_state=roleplay_state, roleplay_turn_id=turn_id,
            degrade_state=guard_status_for(self.session_id), **extra,
        )

    def _turn_history(self):
        anchor_index = self.turn_user_index()
        return (self.session.messages[:anchor_index],
                self.session.messages[anchor_index].message_id if anchor_index is not None else "")

    def _submit(self, messages, config) -> None:
        host = self._host
        # ChatService.send emits started synchronously.
        request_id = uuid.uuid4().hex
        self.active_request_id = request_id
        host.service.send(messages, config, request_id=request_id, request_acceptance=self._accepts_terminal)

    def complete_reply(self, request_id: str, reply: ChatMessage, *, follow_output, closing=False) -> None:
        host = self._host
        if not self.accepts_request(request_id) or self._reply_write is not None:
            return
        synced, absorbed, ticket = host.store.append_reply(
            self.session, reply, user_anchor=self._turn_user_id or None)
        if ticket is None:
            if not closing:
                self._settle_unavailable_current()
            return
        # 接受即上账：`synced` 就是含这条回复的那一份快照，票据只覆盖它的落盘。
        # 可见会话（`session`——重开/换会话/`done()` 收口读的公开状态）不能等到
        # 票据回来才带上这条回复：那几拍里屏上已有回答、会话却是空的。交付票据
        # 继续只管结算（渲染刷新/会话行/广播/后续），不是消息可见性的门槛。
        self.session = synced
        delivery = ReplyDelivery(host.store, ticket, synced, reply.message_id)
        self._reply_write = delivery
        delivery.start(
            self._host_ref(), lambda state: self._complete_reply_write(
                request_id, synced, reply, absorbed, follow_output, state, closing=closing),
            closing=closing)

    def _complete_reply_write(self, request_id, synced, reply, absorbed, follow_output,
                              state, *, closing=False) -> None:
        if not self.accepts_request(request_id) or self._reply_write is None:
            return
        self._reply_write = None
        host = self._host
        if state != "ok":
            self._settling = False
            if not closing:
                self._settle_unavailable_current()
            return

        publish = host.service.claim_finished(request_id)
        if absorbed:
            host._load()
        else:
            host._render_complete_reply(reply.content)
        self._finish_reply()
        if publish is not None:
            publish()
        if self.session_id != synced.session_id or self.active_request_id is not None:
            return
        if not closing:
            self.refresh_sessions()
            if self.session_id != synced.session_id:
                return
        host.pet_link.success()
        host._show_system_notice("对话完成", "AI 已回复完成，点击查看。")
        host._cancel_scroll_pin()
        if follow_output():
            host._bottom()

    def settle_reply_before_close(self) -> None:
        if self._reply_write is not None:
            self._reply_write.finish_before_close()

    def discard_reply(self, request_id: str) -> None:
        if request_id == self.active_request_id:
            self._settle_unavailable_current()

    def fail_reply(self, request_id: str, text: str) -> None:
        host = self._host
        if not self.accepts_request(request_id):
            return
        host._render_error(text)
        self._finish_reply()
        host.pet_link.error(text)
        if self.looks_like_authorization_error(text):
            host._show_system_notice(
                "需要授权",
                "模型服务返回认证失败，点击打开 AI 设置检查 API Key。",
                on_click=host._focus_auth_settings,
            )
        else:
            host._show_system_notice("生成失败", f"对话生成失败：{str(text)[:100]}")
        host._bottom()

    def stop_reply(self, request_id: str) -> None:
        host = self._host
        if not self.accepts_request(request_id):
            return
        host._cancel_scroll_pin()
        host._render_stopped_reply()
        self._finish_reply()

    def _finish_reply(self) -> None:
        self.active_request_id = None
        self._settling = False
        self._reply_write = None
        host = self._host
        host._reset()
