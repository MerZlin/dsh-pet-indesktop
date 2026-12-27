# -*- coding: utf-8 -*-
"""把异常翻成**用户能继续**的一句话；技术原文只进详情与日志。

判据：`D:/dsh-pet-wt-main/docs/HARNESS-PRODUCT-FORM-2026-11-21.md` §13——"错误要给可继续的
自动恢复路径，不把技术原话或下一步作业丢给用户"。

## 为什么要有这一层

2026-11-23 的体验审查（`USER-EXPERIENCE-AUDIT-2026-11-23.md` §5）在 `pet/assistant/` 里数出
14 处把 `{exc}` 直接拼进用户可见句子：任务记录页会把
`PermissionError: [WinError 5] …` 整行打在页面上，鱼群页会显示
`ConnectionRefusedError: [WinError 10061] …`（那个串还是 `harness_config` 拼好递上来的）。
用户既不认识这些字，也不知道下一步做什么；而同一棵树里 `probe_copy` 与 `terminal_report`
是认真分档写成的人话——两套标准并存本身就是缺陷。

## 三条纪律

1. **一句话 + 一个能继续的动作**。`text()` 只给结论与下一步；没动作可给时明说"这次不用
   你做什么"，不许留一句悬空的"失败"。
2. **技术原文不吞**。`detail()` 保留 `TypeName: message`，进 tooltip / 日志 / 诊断——
   排查要查得到，但它不是用户读到的第一行。
3. **认不出来就说认不出来**。未知异常一律落到一句固定的"出了个没预料到的问题"，
   不拿 `str(exc)` 兜底（那正是技术原话上屏的那条路）。已知的少数类型
   （`AiSettingsError` 这类**本来就是中文人话**的）才原样用。

改这一层只动"怎么说"，不动"谁重试、怎么重试"——重试的语义仍归各自的状态机。
"""

from __future__ import annotations

import errno
from typing import Any

#: 未知异常的唯一一句话（与技术无关，也不假装知道原因）。
UNKNOWN = "出了个没预料到的问题"

#: 连接类：本机执行引擎/配置服务连不上。用户能做的是"重开助手"或"稍后再试"。
ENGINE_DOWN = "连不上本机执行引擎"

#: 拿不到配置服务时的两句话（读 / 存分开：用户要知道是"没读到"还是"没存上"）。
CONFIG_DOWN = "读不到设置（本机设置服务这会儿没应答）"
CONFIG_UNSAVED = "设置没有保存（本机设置服务这会儿没应答）"

#: 磁盘与权限（`OSError` 的 `errno` 分档）。
_ERRNO_TEXT = {
    errno.EACCES: "没有权限动这个位置",
    errno.EPERM: "没有权限动这个位置",
    errno.EROFS: "这个位置是只读的",
    errno.ENOSPC: "磁盘满了",
    errno.ENOENT: "那个文件已经不在了",
    errno.EEXIST: "同名的东西已经存在",
    errno.EBUSY: "这个文件正被别的程序占用",
    errno.EMFILE: "打开的文件太多了",
    errno.ENAMETOOLONG: "这个路径太长了",
}

#: **本来就是人话**的异常类型（`str()` 已经是一句中文）：原样用它们自己的话。
_HUMAN_EXCEPTIONS = (
    "AiSettingsError",
    "HarnessUnavailable",
    "CriteriaError",
    "VerifyConfigError",
    "SpillError",
)

#: 技术串里出现这些词就说明那是一条原文，不能端上屏。
TECHNICAL_TOKENS = ("[WinError", "Errno", "Traceback", "JsonRpc", "JSON-RPC",
                    "File \"", "Error:", "error:")


def detail(exc: Any) -> str:
    """技术原文（tooltip / 日志 / 诊断用）。空异常也给一个可读的替代。"""
    if exc is None:
        return ""
    name = type(exc).__name__
    message = str(exc or "").strip()
    return f"{name}: {message}" if message else name


def _unwrap(exc: Any) -> tuple[Any, str]:
    """`ConfigLinkDown` 之类把底层异常包成了 `"TypeName: msg"` 的串：拆回底层再说。

    → ``(底层异常或 None, 那句话)``。拆不开就返回原异常与它的原文。
    """
    source = getattr(exc, "__cause__", None)
    if source is not None:
        return source, str(exc or "")
    return exc, str(exc or "").strip()


def _looks_human(said: str) -> bool:
    """原文本身是不是一句中文人话（没有技术标记、带汉字）。"""
    if not said or any(token in said for token in TECHNICAL_TOKENS):
        return False
    return any("一" <= char <= "鿿" for char in said)


def _is_connection(exc: Any) -> bool:
    names = {cls.__name__ for cls in type(exc).__mro__}
    if names & {"ConnectionError", "ConnectionRefusedError", "ConnectionResetError",
                "ConnectionAbortedError", "TimeoutError", "HarnessTimeout",
                "ConfigLinkDown", "HarnessUnavailable", "URLError"}:
        return True
    return str(exc or "").strip().lower().startswith(("connectionrefusederror",
                                                      "connectionreseterror",
                                                      "connectionabortederror",
                                                      "timeouterror",
                                                      "configlinkdown"))


def _from_oserror(exc: Any) -> str:
    code = getattr(exc, "errno", None)
    if code in _ERRNO_TEXT:
        return _ERRNO_TEXT[code]
    return "动本机文件时出错了"


def text(exc: Any, *, hint: str = "") -> str:
    """异常 → 一句人话（结论 + 下一步）。

    `hint` 是这一处**知道**的下一步（"再点一次保存"、"切回来会重读"），由调用方给；
    不给就只说结论——绝不在这里编一个动作。
    """
    sentence = _sentence(exc)
    hint = str(hint or "").strip().rstrip("。")
    if hint:
        return f"{sentence}；{hint}。"
    return f"{sentence}。"


def _sentence(exc: Any) -> str:
    if exc is None:
        return UNKNOWN
    inner, raw = _unwrap(exc)
    for candidate in (exc, inner):
        if candidate is not None and type(candidate).__name__ in _HUMAN_EXCEPTIONS:
            said = str(candidate or "").strip()
            if said and not any(token in said for token in TECHNICAL_TOKENS):
                return said.rstrip("。")
    for candidate in (exc, inner):
        if candidate is not None and _is_connection(candidate):
            return ENGINE_DOWN
    for candidate in (exc, inner):
        if isinstance(candidate, OSError):
            return _from_oserror(candidate)
    lowered = raw.lower()
    if "connection refused" in lowered or "actively refused" in lowered:
        return ENGINE_DOWN
    if "timeout" in lowered or "timed out" in lowered:
        return ENGINE_DOWN
    return UNKNOWN


def for_config(exc: Any, *, hint: str = "", saving: bool = False) -> str:
    """读/写**设置文档**失败：措辞指向设置服务，不指向对话引擎。

    这里认"这一路失败几乎只有一种原因"——设置页读的是同一份本地配置服务。原文本身是
    一句中文人话（`AiSettingsError` 那种）时仍然用它自己的话，别的都落到同一句上，
    不把 `RuntimeError: …` 这类类名端给用户。
    """
    said = str(exc or "").strip()
    if said and _looks_human(said) and type(exc).__name__ in _HUMAN_EXCEPTIONS:
        return _with_hint(said.rstrip("。"), hint)
    return _with_hint(CONFIG_UNSAVED if saving else CONFIG_DOWN, hint)


def _with_hint(sentence: str, hint: str) -> str:
    hint = str(hint or "").strip().rstrip("。")
    return f"{sentence}；{hint}。" if hint else f"{sentence}。"


__all__ = ["detail", "text", "for_config", "UNKNOWN", "TECHNICAL_TOKENS"]
