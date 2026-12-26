from __future__ import annotations

import logging
import re

WEB_SEARCH_SECTION = "web_search"

_SEARCH_REQUEST = re.compile(
    r"(?:联网|上网|网上|网络|互联网|在线)(?:帮我|去)?(?:搜|查)"
    r"|(?:搜(?:索|一下|一搜)?|查(?:找|询|一下|一查)?)(?:一下)?(?:网络|互联网|网页)"
    r"|\b(?:web search|search (?:the )?(?:web|internet)|look (?:it|.+?) up online)\b", re.I)
_NOT_A_REQUEST = re.compile(
    r"(?:不要|别|不用|不必|无需|禁止|不许|不能|是不是|能否开启|如何|怎么|怎样|是否).*?"
    r"(?:联网|上网|网上|网络|互联网|在线)|\b(?:do not|don't|without|how (?:do|to))\b", re.I)


def web_search_requested(text: str) -> bool:
    text = str(text or "").strip()
    return bool(text and not text.startswith(("记住:", "记住："))
                and _SEARCH_REQUEST.search(text) and not _NOT_A_REQUEST.search(text))


def web_search_config(config) -> dict:
    chat = config.get("chat", {})
    section = chat.get(WEB_SEARCH_SECTION) if isinstance(chat, dict) else None
    return dict(section) if isinstance(section, dict) else {}


def save_web_search(config, **changes) -> str:
    """提交同一个 chat.web_search 段；失败时返回人话，且不留下待写意图。"""
    intent = config.capture_write_intent("chat")
    chat = dict(intent.value) if isinstance(intent.value, dict) else {}
    chat[WEB_SEARCH_SECTION] = {**web_search_config(config), **changes}
    try:
        config.set("chat", chat)
        save = getattr(config, "save_global_changes", config.save)
        if save():
            return ""
    except Exception as exc:  # noqa: BLE001 - 回滚并把保存失败交给调用方显示
        logging.getLogger(__name__).exception("联网搜索设置保存失败")
        error = f"写配置时出错（{type(exc).__name__}）"
    else:
        error = "配置没能写到磁盘（磁盘空间或权限）"
    config.restore_without_intent("chat", intent.value, intent)
    return f"未生效：{error}，联网搜索设置保持不变。"
