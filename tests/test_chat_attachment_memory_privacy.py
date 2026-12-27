# -*- coding: utf-8 -*-
"""4.5.0：普通 AI 对话 / 角色扮演的记忆提炼只接受**用户上屏原话**。

**缺陷原状**（与助手面板 P0-1 同一条链，只是入口不同）：

* `ChatWindow.send_message` 把附件取材结果拼进 `request_text`（喂给模型的那一段，
  1958-1966 行"+ 附件正文"）；
* `ChatService.send` 又把"本轮最后一条纯文本 user 消息"当成档 B 提炼的输入；
* 回合结束后 `ChatService._finished` → `memory_extract_hook` 拿那句去提炼。

于是用户拖进来一份预算表、一份简历、一张截图，那些**文件正文 / 图片 base64** 会被
当成"用户说过的话"写进长期记忆。多模态轮次更糟：最后一条消息是段列表，旧扫描会退回
**上一轮**的用户消息，提炼的是别人的话。

**现在的口径**（复用助手那条已定稿的运行时注记 `ProviderConfig.memory_extract_text`，
不落盘、不新增偏好键，`None` = 没有注入 → 逐字节沿用旧扫描）：

* 手打发送：注**用户手打的那句原话**（附件正文不在里面）；
* 只有附件、一个字都没打：注空串 → 不提炼（合成句「请查看附件」不是原话）；
* 重试：注同一轮的原话（`_last_user_text` 是"原话 + 附件正文"，不能拿它提炼）。

本文件的用例都走**真实产品路径**：真 `ChatWindow` 发送 → 真 `ChatService` → 假
provider（只替换网络）+ 记录 hook（只记参数、不发请求）。所以它们咬的是用户真会
遇到的那条链，不是某个函数单独的行为。
"""

from __future__ import annotations

import json
import os
import time

import shiboken6

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEventLoop  # noqa: E402
from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.chat.models import ProviderConfig  # noqa: E402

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

    def stream(self, messages, config, cancel, **_kwargs):
        self.requests.append([dict(message) for message in messages])
        yield self.answer


def _pump_until(predicate, budget: float = 8.0) -> bool:
    """泵真实事件循环，直到 predicate 成立（worker 线程要真跑完）。"""
    loop = QEventLoop()
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        loop.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 10)
        if predicate():
            return True
    return predicate()


def _window(tmp_path, *, roleplay: bool = False):
    """真对话窗 + 真 ChatService；提炼 hook 换成记录器（不发请求）。"""
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    cfg = Config(tmp_path)
    # 自动压缩会在派发之后自己起一条后台线程再发一次请求；它与本批无关，关掉让
    # `provider.requests[-1]` 唯一指向本轮那条用户消息。
    cfg.set("chat_auto_compact", False)
    if roleplay:
        cfg.set("roleplay_enabled", True)
        cfg.set("roleplay_scene", "深秋的旧书店，窗外下雨。")
    window = ChatWindow(cfg, "shenshen")
    provider = _RecordingProvider()
    window.service.provider = provider
    calls: list = []
    window.service.memory_extract_hook = (
        lambda user_text, reply_text, provider_arg, provider_config:
        calls.append((user_text, reply_text, provider_arg, provider_config)))
    return window, provider, calls


def _retire(window) -> None:
    try:
        window.service.detach()
    except Exception:  # noqa: BLE001 - 收尾路径不许影响断言
        pass
    if shiboken6.isValid(window):
        window.close()
        window.deleteLater()
    app.processEvents()


def _user_message_text(request) -> str:
    """一次请求里**本轮 user 消息**的正文（多段形态取文本段）。"""
    content = request[-1]["content"]
    if isinstance(content, str):
        return content
    return "".join(
        str(part.get("text") or "") for part in content if isinstance(part, dict))


# ------------------------------------------------------------------ 1. 附件正文
def test_attachment_body_never_reaches_memory_extraction(tmp_path):
    """拖一份文件发出去：文件正文进了模型请求，但**没有**进提炼输入。"""
    window, provider, calls = _window(tmp_path)
    try:
        doc = tmp_path / "预算.txt"
        doc.write_text(f"{SENTINEL}\n第二季度预算：先砍一半。", encoding="utf-8")
        window.composer.add_attachments([doc])
        window.input.setPlainText("这份预算说了什么")
        window.send_message()

        assert _pump_until(lambda: calls), "回复完成后必须真的走过一次提炼 hook"
        user_text = calls[0][0]
        assert user_text == "这份预算说了什么", (
            f"提炼输入必须是用户原话，实际是：{user_text!r}")
        assert SENTINEL not in user_text, "附件正文被当成用户原话提炼进记忆了"

        # 反证：附件确实随请求发出去了（否则上面那条断言会因为"根本没发附件"而空转）
        assert provider.requests, "这一轮没有真的发出去"
        sent = _user_message_text(provider.requests[-1])
        assert SENTINEL in sent, "附件正文没有进模型请求：这条用例失去意义"
        assert "这份预算说了什么" in sent
    finally:
        _retire(window)


def test_an_attachments_only_turn_extracts_nothing(tmp_path):
    """只有附件、一个字都没打：合成出来的「请查看附件」不是用户原话，不许提炼。"""
    window, provider, calls = _window(tmp_path)
    try:
        doc = tmp_path / "日志.txt"
        doc.write_text(f"{SENTINEL}\n出错了。", encoding="utf-8")
        window.composer.add_attachments([doc])
        window.send_message()

        assert _pump_until(lambda: provider.requests), "只有附件也要真的发出去"
        # 给提炼一点时间（它若被调用，会在 finished 之后立刻发生）
        _pump_until(lambda: False, budget=0.3)
        assert calls == [], f"没有用户原话时不该提炼，实际提炼输入：{calls}"
    finally:
        _retire(window)


def test_image_base64_never_reaches_memory_extraction(tmp_path):
    """贴图发送：data URI 进了 vision 段，但 base64 不进提炼输入。"""
    window, provider, calls = _window(tmp_path)
    try:
        png = tmp_path / "截图.png"
        image = QImage(8, 6, QImage.Format.Format_RGB32)
        image.fill(0xFF3366)
        assert image.save(str(png))

        window.composer.add_attachments([png])
        window.input.setPlainText("这张图里是什么")
        window.send_message()

        assert _pump_until(lambda: calls), "回复完成后必须真的走过一次提炼 hook"
        assert calls[0][0] == "这张图里是什么"
        assert "base64" not in calls[0][0]

        content = provider.requests[-1][-1]["content"]
        assert isinstance(content, list), "图片必须走既有 vision 多段形态"
        uri = content[1]["image_url"]["url"]
        assert uri.startswith("data:image/png;base64,"), "图片没有真的进请求"
    finally:
        _retire(window)


# ------------------------------------------------------------------ 2. 普通原话（旧行为不变）
def test_plain_user_words_are_still_extracted_exactly_as_before(tmp_path):
    """注入不是"关掉提炼"的另一种写法：纯文字轮照样提炼，且就是那句原话。

    这一条同时证明**没有附件时旧行为不变**：提炼输入与旧扫描（"本轮最后一条纯文本
    user 消息"）取到的是同一个字符串——纯文字轮的请求正文就是用户打的那句话。
    """
    window, provider, calls = _window(tmp_path)
    try:
        window.input.setPlainText("以后叫我盛一峰")
        window.send_message()

        assert _pump_until(lambda: calls), "纯文字轮也必须提炼"
        assert calls[0][0] == "以后叫我盛一峰"
        assert calls[0][1] == "收到，我读了。"
        # 旧扫描的取值口径：请求里本轮 user 正文（纯文字轮 = 手打的那句）
        assert calls[0][0] == _user_message_text(provider.requests[-1]), (
            "没有附件时提炼输入与旧扫描不一致——既有行为被改掉了")
    finally:
        _retire(window)


# ------------------------------------------------------------------ 3. 重试
def test_retry_of_an_attachment_turn_extracts_only_the_typed_words(tmp_path):
    """重试那一轮：`_last_user_text` 是"原话 + 附件正文"，提炼不许拿它当原话。"""
    window, provider, calls = _window(tmp_path)
    try:
        doc = tmp_path / "预算.txt"
        doc.write_text(f"{SENTINEL}\n第二季度预算：先砍一半。", encoding="utf-8")
        window.composer.add_attachments([doc])
        window.input.setPlainText("这份预算说了什么")
        window.send_message()
        assert _pump_until(lambda: calls), "第一轮必须真的走过一次提炼 hook"

        window.retry_last()
        assert _pump_until(lambda: len(calls) >= 2), "重试那一轮也必须走过提炼 hook"
        assert calls[1][0] == "这份预算说了什么", (
            f"重试的提炼输入不是用户原话：{calls[1][0]!r}")
        assert SENTINEL not in calls[1][0]
        # 反证：重试确实带着上一轮的附件正文重新发了
        retried = _user_message_text(provider.requests[-1])
        assert SENTINEL in retried, "重试没有带上附件正文：这条用例失去意义"
    finally:
        _retire(window)


# ------------------------------------------------------------------ 4. 角色扮演同一条链
def test_roleplay_turns_use_the_same_rule(tmp_path):
    """开着角色扮演也是同一个窗口、同一条发送路径：提炼只认手打的那句。"""
    window, provider, calls = _window(tmp_path, roleplay=True)
    try:
        doc = tmp_path / "线索.txt"
        doc.write_text(f"{SENTINEL}\n旧书店的账本。", encoding="utf-8")
        window.composer.add_attachments([doc])
        window.input.setPlainText("看看这本账本")
        window.send_message()

        assert _pump_until(lambda: calls), "角色扮演轮也必须照常提炼"
        assert calls[0][0] == "看看这本账本"
        assert SENTINEL not in calls[0][0]
        assert SENTINEL in _user_message_text(provider.requests[-1])
    finally:
        _retire(window)


# ------------------------------------------------------------------ 5. 注入面不落盘
def test_the_injected_field_never_lands_on_disk(tmp_path):
    """运行时注记不落盘：磁盘上的 provider / 主配置形状一个字都不变。"""
    window, _provider, _calls = _window(tmp_path)
    try:
        window.input.setPlainText("这一句会被注进提炼面")
        window.send_message()
        _pump_until(lambda: False, budget=0.2)

        active = window.settings.active_config
        assert active.memory_extract_text == "这一句会被注进提炼面", (
            "注入没有发生在真实发送路径上")
        for include_secret in (True, False):
            payload = active.to_dict(include_secret)
            assert "memory_extract_text" not in payload
            assert set(payload) == {
                "name", "base_url", "chat_path", "model", "api_key_ref", "api_key",
                "timeout", "temperature", "max_tokens", "vision_model",
                "vision_same_as_chat", "vision_base_url", "vision_api_key_ref",
                "vision_api_key", "verify_ssl", "thinking", "reasoning_effort",
            } - (set() if include_secret else {"api_key", "vision_api_key"})
        assert "memory_extract_text" not in json.dumps(window.config.data, default=str), (
            "运行时注记写进了主配置（会落盘）")
        # 与助手侧同一个字段的默认值仍是 None（旧调用方逐字节沿用旧扫描）
        assert ProviderConfig("openai-main").memory_extract_text is None
    finally:
        _retire(window)
