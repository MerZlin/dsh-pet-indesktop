"""跨任务界面的统一状态文案。"""

STATUS_WORDS = {
    "pending": "排队中",
    "queued": "排队中",
    "spawned": "进行中",
    "running": "进行中",
    "active": "进行中",
    "done": "已完成",
    "completed": "已完成",
    "settled": "已完成",
    "committed": "已交付",
    "delivered_unverified": "已答复",
    "failed": "失败",
    "refused": "未派出",
    "cancelled": "已取消",
    "stopped": "已停止",
    "unconfirmed": "未确认",
    "unreported": "未回报",
    "unknown": "结果未知",
    "conflict": "结果未知",
    "exited": "已完成",
}


def status_word(state: object, *, fallback: str = "状态未知") -> str:
    """把状态值映射为跨视图固定用户词。"""
    return STATUS_WORDS.get(str(state or ""), fallback)
