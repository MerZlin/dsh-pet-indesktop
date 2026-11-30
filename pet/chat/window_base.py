from __future__ import annotations

from PySide6.QtCore import QRectF, QTimer, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath
from PySide6.QtWidgets import QPushButton

from . import themes as chat_themes
from .clear_confirm import confirm_clear_current_session
from .delete_confirm import confirm_dialog
from .lifecycle import release_window_when_idle
from .session_controller import SessionController

_PAGE_SIZE = 50


class ChatWindowView:
    """Shared Qt projection and lifecycle hooks; no session transitions."""

    @property
    def session(self):
        return self._controller.session

    @property
    def character_id(self) -> str:
        return self._controller.character_id

    @property
    def _active_request_id(self) -> str | None:
        return self._controller.active_request_id

    def _current_session_id(self) -> str:
        return self._controller.session_id

    def _refresh_sessions(self) -> None:
        self._controller.refresh_sessions()

    def _order_session_rows(self, _sessions) -> None:
        pass

    def _new_session(self):
        return self._controller.create_session()

    def new_session(self) -> None:
        self._controller.new_session()

    def select_session(self, session_id: str) -> None:
        self._controller.select_session(session_id)

    def delete_current_session(self) -> None:
        self._delete_sessions((self._current_session_id(),))

    def clear_session(self) -> None:
        self._controller.clear_session()

    def append_look_sync(self, user_text: str, reply: str) -> bool:
        return self._controller.append_look_sync(user_text, reply)

    def _reply_pending(self) -> bool:
        return self._controller.reply_pending

    def switch_character(self, character_id: str) -> None:
        self._controller.switch_character(character_id)

    def send_message(self) -> None:
        self._controller.send_message()

    def retry_last(self) -> None:
        self._controller.retry_last()

    def _begin_generation(
        self, text: str, *, image_payloads: list[dict] | None = None,
        spoken_text: str | None = None,
    ) -> None:
        self._controller.generate(text, image_payloads=image_payloads, spoken_text=spoken_text)

    def _turn_user_index(self) -> int | None:
        return self._controller.turn_user_index()

    def _chat_memory(self):
        return self._controller.chat_memory()

    def _memory_injection(self):
        return self._controller.memory_injection()

    @staticmethod
    def _looks_like_authorization_error(text: str) -> bool:
        return SessionController.looks_like_authorization_error(text)

    def _show_system_notice(self, title: str, message: str, *, on_click=None) -> None:
        self._controller.show_system_notice(title, message, on_click=on_click)

    def _error(self, request_id: str, text: str) -> None:
        self._controller.fail_reply(request_id, text)

    def _stopped(self, request_id: str) -> None:
        self._controller.stop_reply(request_id)

    def _show_session_issue(self, message: str) -> None:
        self.status.setText(message)

    def _confirm_session_deletion(self, count: int) -> bool:
        return confirm_dialog(count, self)

    def _after_session_deletion(self) -> None:
        pass

    def _has_send_attachments(self) -> bool:
        return False

    def _after_remember_command(self) -> None:
        pass

    def _input_text(self) -> str:
        return self.input.toPlainText().strip()

    def _cancel_scroll_pin(self) -> None:
        self._scroll_pin_timer.cancel()

    def _mount_pending_reply(self) -> None:
        self._bubble = self._add("assistant", "")
        self._bubble.set_state("streaming")
        self._bubble.retry_requested.connect(self.retry_last)
        self._text = ""

    def _on_pet_moved(self, _pet=None) -> None:
        if self.follow_pet and self.isVisible() and not self._follow_reposition_timer.isActive():
            self._follow_reposition_timer.start()

    def _reposition_after_pet_move(self) -> None:
        if self.follow_pet and self.isVisible():
            self.position_near_pet()

    def toggle_always_on_top(self) -> None:
        on = self.pin_button.isChecked()
        self.config.set("chat_always_on_top", on)
        self.config.save()
        self.set_chat_always_on_top(on)

    def set_chat_always_on_top(self, on: bool) -> None:
        """切换聊天窗置顶；保留位置、尺寸与可见/激活状态。"""
        was_visible = self.isVisible()
        was_active = self.isActiveWindow()
        geometry = self.geometry()
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, bool(on))
        self.setGeometry(geometry)
        if was_visible:
            self.show()
            if was_active:
                self.activateWindow()
        self.pin_button.blockSignals(True)
        self.pin_button.setChecked(bool(on))
        self.pin_button.blockSignals(False)

    def _insert_load_earlier_row(self) -> None:
        row = QPushButton(self.timeline_host)
        row.setObjectName("load-earlier-button")
        row.setCursor(Qt.CursorShape.PointingHandCursor)
        row.clicked.connect(self._load_earlier)
        self.message_host_layout.insertWidget(0, row, 0, Qt.AlignmentFlag.AlignHCenter)
        self._load_earlier_row = row
        self._update_load_earlier_row()

    def _update_load_earlier_row(self) -> None:
        if self._load_earlier_row is not None:
            self._load_earlier_row.setText(f"加载更早消息（还有 {self._hidden_count} 条）")

    def _remove_load_earlier_row(self) -> None:
        row = self._load_earlier_row
        self._load_earlier_row = None
        if row is not None:
            self.message_host_layout.removeWidget(row)
            row.deleteLater()

    def _clear_message_rows(self) -> None:
        # 切会话/清空：旧会话排着的那一拍贴底属于旧内容，先作废再重排
        self._scroll_pin_timer.cancel()
        while self.message_host_layout.count() > 1:
            item = self.message_host_layout.takeAt(0)
            self._delete_layout_item(item)
        self._bubbles.clear()
        self._bubble = None
        self._load_earlier_row = None
        self._hidden_count = 0
        self._prepend_anchor = None

    @staticmethod
    def _delete_layout_item(item) -> None:
        if item is None:
            return
        layout = item.layout()
        if layout is not None:
            ChatWindowView._delete_layout(layout)
            return
        widget = item.widget()
        if widget is not None:
            widget.deleteLater()

    @staticmethod
    def _delete_layout(layout) -> None:
        while layout.count():
            ChatWindowView._delete_layout_item(layout.takeAt(0))

    def _update_bubble_widths(self) -> None:
        for bubble in self._bubbles:
            self._set_bubble_width(bubble)

    def _remove_bubble(self, bubble) -> None:
        if bubble is None:
            return
        for index in range(0, self.message_host_layout.count() - 1):
            item = self.message_host_layout.itemAt(index)
            row = item.layout() if item else None
            if row is None:
                continue
            found = any(row.itemAt(i).widget() is bubble for i in range(row.count()))
            if found:
                self.message_host_layout.takeAt(index)
                self._delete_layout(row)
                break
        if bubble in self._bubbles:
            self._bubbles.remove(bubble)
        bubble.deleteLater()
        if bubble is self._bubble:
            # 悬挂引用防护：删掉的流式气泡不能再被下一轮 _started/_activity 碰到
            self._bubble = None
        self._set_empty_state(not self._bubbles)

    def _focus_chat(self) -> None:
        """把聊天窗口带回前台，供系统通知点击后跳回页面处理。"""
        if self.isMinimized():
            self.showNormal()
        self.show()
        self.raise_()
        self.activateWindow()

    def _focus_auth_settings(self) -> None:
        if callable(self._auth_callback):
            self._auth_callback()
        else:
            self._focus_chat()

    def _started(self, request_id: str) -> None:
        if request_id != self._active_request_id:
            return
        self.status.setText("思考中…")
        self.status_dot.setProperty("state", "busy")
        self.composer.set_busy(True)
        if self._bubble:
            self._bubble.set_state("streaming")
        self.pet_link.thinking()

    def _refresh_status_style(self) -> None:
        self.status_dot.style().unpolish(self.status_dot)
        self.status_dot.style().polish(self.status_dot)

    def _is_near_bottom(self, threshold: int = 24) -> bool:
        bar = self.scroll.verticalScrollBar()
        return bar.value() >= bar.maximum() - threshold

    def _confirm_clear_current_session(self) -> bool:
        return confirm_clear_current_session(self)

    def _delete_sessions(self, session_ids) -> bool:
        return self._controller.delete_sessions(session_ids)

    def _reset(self) -> None:
        self._discard_pending_output()
        self.status.setText("就绪")
        self.status_dot.setProperty("state", "ready")
        self.composer.set_busy(False)
        self._refresh_status_style()

    def done(self, result: int) -> None:
        self._before_close()
        self._controller.close()
        self._cancel_scroll_pin()
        self._finish_window(result)

    def _before_close(self) -> None:
        self._controller.settle_reply_before_close()

    def _render_complete_reply(self, text: str) -> None:
        if self._bubble:
            self._bubble.set_content(text)
            self._bubble.set_state("normal")

    def _finish_window(self, result: int) -> None:
        self.set_pet_window(None)
        super().done(result)
        release_window_when_idle(self, self.service)

    def closeEvent(self, event) -> None:
        # QDialog reaches done() via reject() only if the window is still visible.
        super().closeEvent(event)

    def _render_history_message(self, message) -> None:
        self._add(message.role, message.content)

    def _prepend_history_message(self, message) -> None:
        self._prepend(message.role, message.content)

    def _load(self) -> None:
        self._clear_message_rows()
        messages = self.session.messages
        self._hidden_count = max(0, len(messages) - _PAGE_SIZE)
        self._bulk_loading += 1
        try:
            if self._hidden_count:
                self._insert_load_earlier_row()
            for message in messages[-_PAGE_SIZE:]:
                self._render_history_message(message)
        finally:
            self._bulk_loading -= 1
        self._set_empty_state(not messages)
        # 批量结束统一一次全量宽度刷新（批量期间每条只设自己的宽度，消 O(n²)）
        self._update_bubble_widths()
        # 切会话=整页重排：旧会话「读到半途」的意愿不带过来，新会话必须落底（P1-1）
        self._bottom(always=True)

    def _load_earlier(self) -> None:
        """把再往前一页插入到已有气泡之上；视口锚定在原第一条，不滚回底部。"""
        if self._hidden_count <= 0:
            return
        messages = self.session.messages
        start = max(0, self._hidden_count - _PAGE_SIZE)
        chunk = messages[start:self._hidden_count]
        anchor = self._bubbles[0] if self._bubbles else None
        anchor_y = anchor.y() if anchor is not None else 0
        bar = self.scroll.verticalScrollBar()
        old_value = bar.value()
        self._bulk_loading += 1
        try:
            for message in reversed(chunk):
                self._prepend_history_message(message)
            self._hidden_count = start
            if self._hidden_count:
                self._update_load_earlier_row()
            else:
                self._remove_load_earlier_row()
        finally:
            self._bulk_loading -= 1
        self._set_empty_state(False)
        self._update_bubble_widths()
        if anchor is not None:
            # 视口锚定：prepend 后内容高度会异步继续长（气泡折行/渲染），单次
            # 补偿会被后续布局甩飞——挂起锚点，由 rangeChanged 反复追平。
            self._prepend_anchor = (anchor, anchor_y - old_value)
            QTimer.singleShot(0, self, self._apply_prepend_anchor)

    def paintEvent(self, event) -> None:  # noqa: N802
        if self._bg_pixmap is None:
            return super().paintEvent(event)
        target = self.phone_shell.geometry()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(target), 20.0, 20.0)
        painter.setClipPath(clip)
        painter.fillPath(clip, QColor("#ffffff"))
        if self._bg_scaled is None or self._bg_scaled_size != target.size():
            self._bg_scaled = chat_themes.scale_background_pixmap(
                self._bg_pixmap, target.width(), target.height(), self._bg_fill,
            )
            self._bg_scaled_size = target.size()
        focus = chat_themes.background_focus_rect(
            self._bg_theme, self.config.get('chat_bg_crops', {}), self._bg_value,
        )
        x, y = chat_themes.background_draw_offset(
            target.x(), target.y(), target.width(), target.height(),
            self._bg_scaled.width(), self._bg_scaled.height(), focus, self._bg_fill,
        )
        painter.setOpacity(self._bg_opacity)
        painter.drawPixmap(x, y, self._bg_scaled)
        painter.setOpacity(1.0)
        if self._bg_theme is not None:
            painter.fillPath(clip, QColor(*chat_themes.scrim_rgba(self._bg_theme)))
        painter.end()

    def _on_scroll_value_changed(self, _value: int) -> None:
        """用户滚动位置决定是否继续跟随输出；上翻阅读时暂停自动滚底。

        程序自己贴底（``_auto_scrolling`` 置位）不改写跟随状态：贴底动作本身
        也发 valueChanged，若在这里当作用户意图，就会把「跟随」误判成 False。
        """
        if self._auto_scrolling:
            return
        self._prepend_anchor = None  # 用户接管滚动：解除 prepend 视口锚定
        following = self._is_near_bottom()
        self._stream_follow_output = following
        if not following:
            # 用户主动上翻 = 明确的阅读意图：作废已经排上的迟到一拍，之后内容再长
            # 也不把他拽回底部（回到接近底部时由 _bottom/翻页重新置位）。只清跟随
            # 标记不够——那一拍没有句柄时照样会到点（Astra P1-04）。
            self._scroll_pin_timer.cancel()

    def _on_scroll_range_changed(self, _minimum: int, _maximum: int) -> None:
        """内容高度变化后补上贴底（布局晚于写入的最大值在此追平）。"""
        if self._prepend_anchor is not None:
            # prepend 锚定优先于贴底：用户正在读更早的历史
            self._apply_prepend_anchor()
            return
        if self._stream_follow_output:
            self._apply_bottom()

    def _bottom(self, *, always: bool = False) -> None:
        """把会话钉到最新内容底部，并在布局随后长高时继续跟到底。

        ``always=True`` 用于「用户自己刚发了一条消息」：他此刻多半就在底部，
        且刚发的内容理应入视——这里显式恢复跟随，不用旧的跟随状态挡掉。
        """
        if always:
            self._stream_follow_output = True
        self._prepend_anchor = None  # 显式贴底：解除 prepend 视口锚定
        self._apply_bottom()
        # 布局落定可能晚于本次调用（内容高度尚未重算，maximum 仍为 0）：补一拍给
        # 下一轮事件循环，由窗口持有的单发计时器排（可取消、可合并）。不再用
        # QTimer.singleShot——那种回调没有句柄，用户中途上翻时迟到的这一拍照样把
        # 他拽回底部（Astra P1-04）。
        self._scroll_pin_timer.request()

    def _apply_bottom(self) -> None:
        # 用户接管滚动（上翻阅读）之后一律不贴底：迟到的一拍到点也不许把他拽回
        # 底部。旧判据是 `self._scroll_pin and not self._stream_follow_output`，只在
        # 两个标记「不一致」时才拦，用户上翻恰好把它们都置 False ⇒ 反而放行。
        if not self._stream_follow_output:
            return
        bar = self.scroll.verticalScrollBar()
        self._auto_scrolling = True
        try:
            bar.setValue(bar.maximum())
        finally:
            self._auto_scrolling = False

    def _read_background(self, key, resolve):
        self._bg_value = str(self.config.get(key, "") or "").strip()
        try:
            opacity = int(self.config.get(f"{key}_opacity", 100))
        except (TypeError, ValueError):
            opacity = 100
        self._bg_opacity = max(10, min(100, opacity)) / 100.0
        fill = str(self.config.get(f"{key}_fill", "cover") or "cover")
        self._bg_fill = fill if fill in {"cover", "contain", "stretch"} else "cover"
        self._bg_theme = (
            chat_themes.get_theme(self._bg_value[8:])
            if self._bg_value.startswith("builtin:") else None
        )
        return resolve(self._bg_value)

    def _is_session_visible(self) -> bool:
        return self.isVisible()

    def _is_session_active(self) -> bool:
        return self.isActiveWindow()

    def _discard_failed_reply(self) -> None:
        self._remove_bubble(self._bubble)

    def _discard_pending_output(self) -> None:
        pass

    def set_pet_window(self, pet_window=None) -> None:
        old = self._follow_pet_window
        if old is not None and hasattr(old, "remove_position_listener"):
            old.remove_position_listener(self._on_pet_moved)
        self._follow_pet_window = None
        self.pet_link.set_window(pet_window)
        self._on_pet_window_changed()
        if self.follow_pet and pet_window is not None and hasattr(pet_window, "add_position_listener"):
            pet_window.add_position_listener(self._on_pet_moved)
            self._follow_pet_window = pet_window

    def _on_pet_window_changed(self) -> None:
        pass

    def refresh_settings(self) -> None:
        self.settings = self.config.chat_settings()
        self._refresh_provider_label()
        self._apply_character_theme()
        self._style()
        self._refresh_sessions()
        desired_pin = bool(self.config.get("chat_always_on_top", False))
        if desired_pin != bool(self.windowFlags() & Qt.WindowType.WindowStaysOnTopHint):
            self.set_chat_always_on_top(desired_pin)
        else:
            self.pin_button.setChecked(desired_pin)

    def _pin_bubble(self, bubble) -> None:
        text = (bubble.content or "").strip()
        if text:
            self._show_memory_pin_notice(self._controller.memory_pin_notice(text))

    def _before_generation(self) -> None:
        pass

    def _generation_summary(self):
        return None

    def _set_generation_input(self, _config, _spoken_text) -> None:
        pass

    def _set_message_images(self, _messages, _text, _image_payloads) -> None:
        pass

    def _apply_prepend_anchor(self) -> None:
        """把视口追平到 prepend 前的锚点气泡位置（加载更早消息不跳屏）。"""
        pending = self._prepend_anchor
        if pending is None:
            return
        anchor, offset = pending
        try:
            self.message_host_layout.activate()
            anchor_y = anchor.y()
        except RuntimeError:
            self._prepend_anchor = None  # 锚点气泡已随会话切换销毁
            return
        bar = self.scroll.verticalScrollBar()
        target = max(0, anchor_y - offset)
        if bar.value() != target:
            self._move_to_prepend_anchor(bar, target)

    def _move_to_prepend_anchor(self, bar, target: int) -> None:
        bar.setValue(target)
