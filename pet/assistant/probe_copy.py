# -*- coding: utf-8 -*-
"""一次连接探测的**结局**翻成人话（设置页重构 B4）。

规格：`D:/dsh-pet-4.5/evidence/45/SETTINGS-REBUILD-SPEC-2026-11-21.md` §3.2。

## 为什么需要这一层

`ai_settings_client.probe_connection` 给出的是**可核分类**（`ProbeResult.kind`），
分类名是给机器用的（`unauthorized` / `not_found` / …）；面板过去把
`ProbeResult.message` 直接端上屏，于是同一个"某种失败"在不同分支下说法不一致，而
"密钥被拒"与"地址里少了 /v1"这两件完全不同的下一步也读不出区别。这一层是**唯一**
把 kind 翻成"用户下一步做什么"的地方：页面与状态行都不许自己拼第二句。

## 三条纪律

1. **§3.2 那张表逐字照抄**（`PROBE_FAILURES`）。改一个字就是缺陷，不是润色。
   唯一例外是 `list_only` 那一句（2026-11-25 用户口径，改为「连上了，模型列表已更新
   （还没真发过一次提问）。」——原句里的「鉴权 / 推理」是内部词）；例外写在表里那一行
   上方，别处不许再有第二个偏离。
2. **未知 kind 只许落到一句「未知错误」**，不许为新出现的类目现编一句听起来很懂的
   文案：编出来的句子会比沉默更难查。兜底沿用既有口径——先如实转述
   `ProbeResult.message`（那句本来就是探测层自己写的、不含凭据的人话），连它都空着
   时才落到 :data:`PROBE_UNKNOWN`。这两条是"照现有兜底口径办"的落地。
3. **`{code}` 从探测层那句话里取**：`ProbeResult` 没有单独的 code 字段，探测层把它写
   在 `message` 里（`服务端返回 503` / `该模型不可用（HTTP 404）`）。取不到时**不许**
   把空串拼进括号（「服务端回了 ：」那种句子），改用该类的无码变体。
"""

from __future__ import annotations

import re
from typing import Any

# ---------------------------------------------------------------- §3.2 逐字表
#: 规格 §3.2 的失败映射表（逐字）。键就是 `ProbeResult.kind`。
PROBE_FAILURES = {
    "unauthorized": "密钥被拒绝：检查密钥，或者换一个。",
    "not_found": "这个地址没有 /models：看看是不是多了或少了 /v1。",
    "unreachable": "连不上这个地址：检查地址和网络。",
    "timeout": "请求超时：稍后重试。",
    "server_error": "服务端回了 {code}：稍后重试。",
    "unsupported_protocol": "这一版不支持这种连接方式。",
    "model_unavailable": "列表通了，但这个名字不能用（{code}）：检查模型名和权限。",
    # 2026-11-25（用户口径）：原句是「连上了，只验了列表和鉴权；没有验证推理。」——
    # 「鉴权」「推理」都是我们内部的词，而用户此时真正要知道的是"列表更新了，但我没替你
    # 花过钱问过模型"。这是本表**唯一**一处有意偏离 §3.2 逐字的地方（理由在此，不在别处）；
    # 其余 kind 的失败文案一个字都没动。
    "list_only": "已连接，尚未测试对话。",
}

#: 表里那两句带 `{code}`：探测层没说清状态码时用的无码变体（不是新编的口径，
#: 是把括号去掉的同一条判据——空括号比不写更糟）。
PROBE_FAILURES_NO_CODE = {
    "server_error": "服务端出错了：稍后重试。",
    "model_unavailable": "列表通了，但这个名字不能用：检查模型名和权限。",
}

# ---------------------------------------------------------------- 表外但真实存在的类目
#: `probe_connection` 还会给出这几类结局：它们不在 §3.2 的表里（那张表只收"用户能
#: 据此改点什么"的失败），但同样是**已知**结局，必须有一句人话而不是掉进兜底。
#: 每一条都照探测层自己的 message 改写，不新增判据。
PROBE_OTHER = {
    # 地址不是 http(s) 开头：探测层根本没发请求
    "bad_url": "这个地址不像一个网址：要以 https:// 开头。",
    # 用户/窗口关掉了等待
    "cancelled": "这次探测被取消了：没有改动任何设置。",
    # 列表通了、模型也真答上了（成功）
    "model_ok": "连上了：列表通，这个模型也能推理。",
    # 列表通了，模型这一侧另有四种失败
    "model_error": "列表通了，但这个模型推理失败（{code}）：稍后重试。",
    "model_error_no_code": "列表通了，但这个模型推理失败：稍后重试。",
    "model_timeout": "列表通了，但这个模型推理超时：换个模型或稍后重试。",
    "model_invalid_response": "列表通了，但这个模型没给出有效的推理结果：检查模型名。",
}

# ---------------------------------------------------------------- 请求中 / 成功三态
#: 请求中（进行时）。§3.2：「状态行 `正在读取模型列表…`（进行时）」。
PROBE_FETCH_PENDING = "正在读取模型列表…"
#: 「测试连接」进行的那个词（沿用页面上已有的那个词，不另造一个）。
PROBE_TEST_PENDING = "测试中…"
#: 成功三态（§3.2，照 Kimi §5.4 的 `done/noNew/empty` 分开）。
PROBE_ADDED = "已更新：新增 {n} 个模型"
#: 远端没有新 id、但已有模型的 facts（窗口/能力/输出上限）被更新了。
PROBE_UPDATED = "已更新：更新了 {n} 个模型的参数"
#: 同一次探测既新增了模型、又更新了已有模型的 facts。
PROBE_ADDED_AND_UPDATED = "已更新：新增 {n} 个模型，更新 {m} 个模型的参数"
PROBE_NO_NEW = "远端模型都在列表里了"
PROBE_EMPTY = "这个地址没有返回任何模型"
PROBE_LIST_READ = "连上了，已读取模型列表，尚未测试提问。"

#: 未知 kind 的唯一兜底（见模块文档第 2 条）。
PROBE_UNKNOWN = "未知错误：这次探测没有给出可识别的原因；稍后重试。"

#: 成功类 kind（这两类时"读到了什么"比"成没成"更重要，句子由三态给）。
OK_KINDS = ("list_only", "model_ok")

_HTTP_CODE = re.compile(r"(?<!\d)([1-5]\d\d)(?!\d)")


def http_code(message: Any) -> str:
    """从探测层那句话里取 HTTP 状态码（取不到返回空串，不猜一个）。"""
    found = _HTTP_CODE.search(str(message or ""))
    return found.group(1) if found else ""


def _fill(template: str, code: str) -> str:
    return template.replace("{code}", code) if code else template


def text_for(kind: str, *, code: str = "", message: str = "") -> str:
    """一个 `ProbeResult.kind` → 一句人话（已知类目走表，未知走兜底）。"""
    name = str(kind or "").strip()
    if name in PROBE_FAILURES:
        template = PROBE_FAILURES[name]
        if "{code}" in template:
            resolved = code or ""
            if not resolved:
                return PROBE_FAILURES_NO_CODE[name]
            return _fill(template, resolved)
        return template
    if name in PROBE_OTHER:
        template = PROBE_OTHER[name]
        if "{code}" in template:
            if not code:
                return PROBE_OTHER["model_error_no_code"]
            return _fill(template, code)
        return template
    # 未知 kind：先如实转述探测层自己那句话，连它都没有才用那句兜底
    said = str(message or "").strip()
    return said or PROBE_UNKNOWN


def tone_for(kind: str) -> str:
    """状态行的语气（与既有 `_probe_result` 同一套：ok / warn / fail）。"""
    name = str(kind or "").strip()
    if name in OK_KINDS:
        return "warn" if name == "list_only" else "ok"
    return "fail"


def result_text(result: Any) -> str:
    """一个 `ProbeResult` → 屏幕上那一句（失败/成功都走同一张表）。"""
    kind = str(getattr(result, "kind", "") or "")
    message = str(getattr(result, "message", "") or "")
    return text_for(kind, code=http_code(message), message=message)


def fetch_text(result: Any, *, added: int, returned: int, updated: int = 0) -> str:
    """「获取模型」那一次的结果句：三态（新增 n / 都在 / 空）或失败那一条。

    `returned` 是远端这一次真正返回的模型个数（0 = 这个地址没有模型），`added` 是
    合并进草稿的新增个数，`updated` 是已有模型 facts 真的变化（并被合并）的个数。
    `added` 与 `updated` 分开是因为"远端有新模型"与"模型清单没变、但既有模型的窗口/
    能力被更新了"是两件事，用户看到的回执必须与实际落盘内容一致。

    **只验了列表的那一次要把这件事说出来**（2026-11-22，设计 §2）：`list_only` 是三态
    之外的第三种事实——同步是成了，可推理没验过。改前这里不看 kind，`added == 0` 就回
    「远端模型都在列表里了」，句子读作全部成功，却被配上警告色：文案与颜色说的是两件
    不同的事。句尾明确标出对话测试仍未执行。
    """
    kind = str(getattr(result, "kind", "") or "")
    if kind in OK_KINDS:
        if not returned:
            text = PROBE_EMPTY
        elif added and updated:
            text = PROBE_ADDED_AND_UPDATED.format(n=added, m=updated)
        elif added:
            text = PROBE_ADDED.format(n=added)
        elif updated:
            text = PROBE_UPDATED.format(n=updated)
        else:
            text = PROBE_NO_NEW
        if kind == "list_only":
            text = f"{text}，尚未测试对话。"
        return text
    return result_text(result)


#: 全部人话（守卫遍历用：逐条非空、互不相同——同一个说法不能同时表示两件事）。
ALL_COPY = (
    *PROBE_FAILURES.values(),
    *PROBE_FAILURES_NO_CODE.values(),
    *PROBE_OTHER.values(),
    PROBE_FETCH_PENDING,
    PROBE_TEST_PENDING,
    PROBE_ADDED,
    PROBE_UPDATED,
    PROBE_ADDED_AND_UPDATED,
    PROBE_NO_NEW,
    PROBE_EMPTY,
    PROBE_LIST_READ,
    PROBE_UNKNOWN,
)


def known_kinds() -> tuple[str, ...]:
    """本模块认识的**探测结局**名字（不含 `model_error_no_code` 这种内部变体名）。"""
    names = [name for name in PROBE_FAILURES]
    names.extend(name for name in PROBE_OTHER if name != "model_error_no_code")
    return tuple(names)
