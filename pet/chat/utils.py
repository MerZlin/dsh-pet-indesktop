"""共享聊天纯函数：会话标题等字符串/数据变换。

两套 UI 各自维护过一份几乎相同的 _short_title；本模块统一实现，通过
`localize_time` 参数保留两边的历史行为差异（详见函数 docstring）。

`probe_offthread` 是「测试连接」那条后台线程的**唯一**主体：两个设置对话框各起
一根线程，但跑的必须是同一个模块级函数——把页面自己的绑定方法交给线程，线程帧就成
了控件的持有者（`pet/qt_delivery.py` 记的那族 `0xC0000005` / `0xC0000374`）。
"""

from __future__ import annotations

from datetime import datetime


def probe_offthread(call, post) -> None:
    """worker：跑一次连接测试，把 `(ok, message)` 投回 GUI 线程。

    `call` 是普通的可调用（`partial(test_connection, 临时配置, timeout=10.0)`），
    `post` 是 `offthread.ResultPort.port()` 的记号句柄：线程帧里没有控件、没有
    QObject。异常必须变成**可见的失败结果**——这里是后台线程，异常一旦逃出去线程
    直接死掉，按钮永远停在"测试中…"（issue #375 的现场）；错误文本过凭据闸（与
    providers 的 HTTP 错误正文同一道闸），绝不把 key 明文带上屏。

    投递口延迟 import：本模块只放纯函数，`_short_title` 也被无 Qt 的搜索路径用着，
    不该因为这一支把 PySide6 拖进那条 import 图。
    """
    from . import agent_progress
    from ..assistant import offthread

    try:
        ok, message = call()
    except Exception as exc:  # noqa: BLE001 - worker 必须有失败出口
        detail = agent_progress.safe_error_text(exc) or "连接测试失败"
        ok, message = False, f"测试连接失败：{detail}"
    offthread.deliver(post, (bool(ok), str(message)), what="连接测试结局")


def _clip_title(text: str) -> str:
    """标题化：压缩空白后截断到 24 字符（超长加 …）。"""
    text = " ".join(str(text).split())
    return text[:24] + ("…" if len(text) > 24 else "")


def _short_title(session, *, localize_time: bool = True) -> str:
    """返回会话的显示标题。

    规则（与两套 UI 历史实现一致）：
    0. ``preview``（轻量列表 ``SessionStore.list_meta`` 预解析的第一条 user
       消息原文）优先于 ``messages``——列表路径不反序列化消息体；
    1. 自定义标题优先（去空白后为空则忽略）；
    2. 否则取第一条非空 user 消息内容，压缩空白后截断到 24 字符（超长加 …）；
    3. 否则回退为「新会话 · HH:MM」，created_at 解析失败则仅「新会话」。

    `localize_time` 控制回退标题中时间戳的时区处理：
    - True（默认，Modern 历史行为；批10 产品修复后 Legacy 调用点同样走默认
      True）：timezone-aware 的 created_at 先转换到本地时区再格式化
      （UTC 存储 → 本地钟点，见 test_requested_regressions.py 固定用例）；
    - False（批10 前 Legacy 的历史行为，现无生产调用方，仅作 API 兼容保留）：
      按存储的钟点原样格式化，不做本地转换。
    naive 时间戳两者结果一致（astimezone 对 naive 视为本地时间、钟点不变）。
    """
    if str(getattr(session, "custom_title", "")).strip():
        return str(session.custom_title).strip()
    preview = str(getattr(session, "preview", "") or "").strip()
    if preview:
        return _clip_title(preview)
    for message in getattr(session, "messages", ()):
        if message.role == "user" and message.content.strip():
            return _clip_title(message.content)
    try:
        created = datetime.fromisoformat(session.created_at)
        if localize_time:
            created = created.astimezone()
        return "新会话 · " + created.strftime("%H:%M")
    except (TypeError, ValueError):
        return "新会话"
