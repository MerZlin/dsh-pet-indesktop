# -*- coding: utf-8 -*-
"""4.5.0 P0-1 记忆隐私：附件正文 / 图片 base64 不得进入记忆提炼。

**缺陷原状**（本文件写下的那一刻的真实链路）：

* `panel._send_text` 把附件取材结果拼进 `request_text`（喂给模型的那一段）；
* `ChatService.send` 又把"本轮最后一条纯文本 user 消息"当成档 B 提炼的输入；
* 回合结束后 `ChatService._finished` → `memory_extract_hook` 拿那句去提炼。

于是用户拖进来一份简历、一份预算表、一张截图，那些**文件正文 / base64** 会被当成
"用户说过的话"写进长期记忆。面板里那句"附件不在链上"的注释与事实相反。

**现在的口径**（`ProviderConfig.memory_extract_text`，运行时注入、不落盘）：
装配侧显式交"用户看得见的那句原话"，提炼不再从请求正文反推。

本文件的用例都走**真实产品路径**：真 `AssistantPanel` 发送 → 真 `ChatService`
→ 假 provider（只替换网络）+ 假提炼 hook（只记录参数、不发请求）。所以它们咬的是
用户真会遇到的那条链，不是某个函数单独的行为。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEventLoop  # noqa: E402
from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.chat.models import ProviderConfig  # noqa: E402
from pet.chat.service import ChatService  # noqa: E402
from pet.config import Config  # noqa: E402

app = QApplication.instance() or QApplication([])

#: 附件正文里的哨兵：它出现在提炼输入里就说明文件内容被当成了用户原话。
SENTINEL = "内部编号-SENTINEL-7f3a-预算表"


class _RecordingProvider:
    """假 provider：只替换网络（`ChatService._Worker` 只要求 `stream(...)`）。

    记录每一次请求的 messages，供"附件真的发出去了"这一侧的反证使用。
    """

    def __init__(self, answer: str = "收到，我读了。") -> None:
        self.answer = answer
        self.requests: list = []

    def stream(self, messages, config, cancel):
        self.requests.append([dict(message) for message in messages])
        yield self.answer


def _pump_until(predicate, budget: float = 8.0) -> bool:
    """泵真实事件循环，直到 predicate 成立（worker 线程要真跑完）。"""
    import time

    loop = QEventLoop()
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        loop.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 10)
        if predicate():
            return True
    return predicate()


def _retire(panel, service) -> None:
    try:
        service.detach()
    except Exception:  # noqa: BLE001 - 收尾路径不许影响断言
        pass
    panel.close()
    panel.deleteLater()
    app.processEvents()


def _user_message_text(request) -> str:
    """一次请求里**本轮 user 消息**的正文（多段形态取文本段）。"""
    content = request[-1]["content"]
    if isinstance(content, str):
        return content
    return "".join(
        str(part.get("text") or "") for part in content if isinstance(part, dict))


# ------------------------------------------------------------------ 3. 注入字段的边界
def test_the_injected_field_never_lands_on_disk():
    """运行时注入面不落盘：磁盘上的 provider 形状一个字都不变。"""
    config = ProviderConfig("openai-main")
    config.memory_extract_text = "用户原话"
    for include_secret in (True, False):
        payload = config.to_dict(include_secret)
        assert "memory_extract_text" not in payload
        assert set(payload) == {
            "name", "base_url", "chat_path", "model", "api_key_ref", "api_key",
            "timeout", "temperature", "max_tokens", "vision_model",
            "vision_same_as_chat", "vision_base_url", "vision_api_key_ref",
            "vision_api_key", "verify_ssl", "thinking", "reasoning_effort",
        } - (set() if include_secret else {"api_key", "vision_api_key"})


def test_a_caller_without_injection_keeps_the_old_scan():
    """普通 AI 对话（有注入字段但没注入 = None）：逐字节沿用旧的扫描逻辑。

    这条钉的是"不许顺手改掉别人的行为"：聊天窗/角色扮演的 `ProviderConfig` 上没有
    这个注记，`ChatService` 必须照旧取"最后一条纯文本用户消息"。
    """
    provider = _RecordingProvider(answer="好。")
    service = ChatService(provider=provider)
    seen: list = []
    service.memory_extract_hook = (
        lambda user_text, reply_text, provider_arg, provider_config:
        seen.append(user_text))
    try:
        config = ProviderConfig("openai-main")
        assert config.memory_extract_text is None
        messages = [
            {"role": "system", "content": "系统"},
            {"role": "user", "content": "第一句"},
            {"role": "assistant", "content": "回答"},
            {"role": "user", "content": "最后一句"},
        ]
        service.finished.connect(lambda rid, _text: service.accept_finished(rid))
        service.send(messages, config)
        assert _pump_until(lambda: seen), "旧调用方也必须照常提炼"
        assert seen == ["最后一句"], f"旧逻辑的取值口径变了：{seen}"
    finally:
        service.detach()
        service.shutdown()
