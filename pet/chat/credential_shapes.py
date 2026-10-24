# -*- coding: utf-8 -*-
"""高置信凭据形态表（**唯一一份**实现，零 Qt / 零磁盘）。

为什么要单独一个模块：这张表本来只服务记忆落库闸（`memory.credential_kind`），
但同一个"什么都不许带出去"的判定现在有四个消费者——记忆落库闸、播报闸
（`agent_progress._credential_kind`）、扮演状态块（`roleplay_state.clean_state`
会把它写进 system 并落盘进会话 JSON）、思考面板出口
（`activity_view.safe_reasoning` 在上屏与落盘前检查**整段** reasoning）。
`memory.py` 会连带拉进 Qt 与配置层，而 `roleplay_state` 是纯函数层
（`tests/test_chat_architecture.py` 之外的 `tests/test_architecture.py` 与
`tests/test_chat_roleplay_state.py` 都要求零 Qt），所以表本体下沉到这里，
`memory.credential_kind` 仍是同一个函数对象（公开 API 一个字没变，**不是第二套口径**）。

只认**能确定是凭据**的形状（前缀 + 足够长的随机串），不做"像密钥就拒"的泛化判断。
取值口径是 fail-closed：误拒一次只是让用户/模型换个说法（可恢复），漏拒一次是
永久落盘 + 每轮注入（不可恢复）。模式名会进日志与审计，**值永远不进**。
"""

from __future__ import annotations

import re
from typing import Any

#: 「左边不能紧贴 ASCII 字母数字」——代替 ``\b`` 的前导断言。
#:
#: 用 ``\b`` 会漏掉**紧贴中文**的完整密钥：Python 的 ``re`` 按 Unicode 判 ``\w``，
#: 汉字也是 ``\w``，所以「牌」与「s」之间根本不存在词边界，``\bsk-`` 匹配不上。
#: 中文用户最自然的写法就是「我的备用令牌sk-…」（不加空格），两道闸会同时失效。
#: 用 ASCII 排除式断言可以拿到 ``\b`` 本来想要的性质（"这不是某个更长标识符的一部分"），
#: 同时让汉字/标点/行首都成为合格的前导。
_NO_ASCII_ALNUM = r"(?<![A-Za-z0-9])"
#: 对应的尾随断言（``\b`` 的替换）：右边不能紧跟 ASCII 字母数字，汉字/标点/行尾都行。
_NO_ASCII_ALNUM_AFTER = r"(?![A-Za-z0-9])"

#: 高置信凭据形态表：``(模式名, 正则)``。
CREDENTIAL_PATTERNS: tuple[tuple[str, "re.Pattern[str]"], ...] = (
    # OpenAI / Anthropic 风格：sk-…、sk-ant-…、sk-proj-…
    ("openai_key", re.compile(
        r"(?i)" + _NO_ASCII_ALNUM + r"sk-(?:ant-|proj-)?[A-Za-z0-9_\-]{16,}")),
    # AWS 访问密钥 ID（AKIA/ASIA + 16 位大写字母数字）
    ("aws_access_key_id", re.compile(
        _NO_ASCII_ALNUM + r"(?:AKIA|ASIA)[0-9A-Z]{16}" + _NO_ASCII_ALNUM_AFTER)),
    # GitHub：ghp_/gho_/ghu_/ghs_/ghr_ 与细粒度 token
    ("github_token", re.compile(_NO_ASCII_ALNUM + r"gh[pousr]_[A-Za-z0-9]{20,}")),
    ("github_fine_pat", re.compile(
        _NO_ASCII_ALNUM + r"github_pat_[A-Za-z0-9_]{20,}")),
    # Slack：xoxb-/xoxp-/xoxa-/xoxr-/xoxs-
    ("slack_token", re.compile(
        _NO_ASCII_ALNUM + r"xox[baprs]-[A-Za-z0-9\-]{10,}")),
    # Google API key（AIza + 35 位；尾部**故意不要求**词边界：- 会打断 \b，
    # 而 {35,40} 已是足够强的形状约束）
    ("google_api_key", re.compile(_NO_ASCII_ALNUM + r"AIza[0-9A-Za-z_\-]{35,40}")),
    # Stripe 私钥（pk_ 是公开的发布密钥，不拦）
    ("stripe_secret_key", re.compile(
        _NO_ASCII_ALNUM + r"(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}")),
    # 私钥块（PEM）
    ("private_key_block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    # JWT（header.payload.signature 三段）
    ("jwt", re.compile(
        _NO_ASCII_ALNUM
        + r"eyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}")),
    # Authorization: Bearer <token>
    ("bearer_token", re.compile(
        r"(?i)" + _NO_ASCII_ALNUM + r"bearer\s+[A-Za-z0-9._\-]{16,}")),
    # 赋值形态的密钥（必须带 ``=`` / ``:``，所以「用 token 鉴权」这类正常记忆不误拒）
    ("password_assignment", re.compile(
        r"(?i)(?:password|passwd|pwd|passphrase)\s*[:=]\s*[^\s,;，。]{6,}")),
    ("api_key_assignment", re.compile(
        r"(?i)(?:api[_\- ]?key|secret[_\- ]?key|access[_\- ]?key|"
        r"client[_\- ]?secret|access[_\- ]?token|auth[_\- ]?token)"
        r"\s*[:=]\s*[^\s,;，。]{8,}")),
    # 中文口述的密码/密钥（「我的密码是 …」，值要 ≥6 个非空白字符才算高置信）
    ("password_cn", re.compile(r"(?:密码|口令|密钥)\s*(?:是|为|[:：=])\s*[^\s,;，。]{6,}")),
)


def credential_kind(text: Any) -> str | None:
    """文本里的高置信凭据形态名；没有 → None。**只回模式名，绝不回值**。

    返回的名字进日志/审计时不含任何原文片段——真出事故时日志只说
    "命中了 openai_key"，不会把密钥再抄一遍。
    """
    body = str(text or "")
    if not body:
        return None
    for name, pattern in CREDENTIAL_PATTERNS:
        if pattern.search(body):
            return name
    return None
