"""Confirm clearing chat records without deleting the conversation."""

from .delete_confirm import confirm_dialog


def confirm_clear_current_session(parent=None) -> bool:
    return confirm_dialog(
        1, parent,
        window_title="清空对话",
        title_text="清空后，该对话的聊天记录将不可恢复",
        detail_text="对话本身会保留，只是里面的消息会被全部清空",
        confirm_text="清空该对话",
    )
