# -*- coding: utf-8 -*-
"""「AI 与助手」独立设置面板（像 Kimi Code 那样的一扇窗）。

**为什么是独立的一扇窗，而不是把旧控件塞进新壳**：连接目录与执行政策是 Harness 的
事实（`harness.connections` / `harness.execution` 两份文档，唯一写者是 Rust 的配置
服务）。面板只是它的一个客户端，桌宠的外观/行为配置不搬进来。以前产品把
`chat_agent_*` 翻译成另一份隐式政策（`harness_session.provider_cli_detail` 把 active
provider 固定变成 `--provider openai`），那就是"声明与执行不同源"的来源；这扇窗读的
是服务端的 `config.schema()` 与 `runtime.describe()`，不自己推导。

**两页**：模型（模型与连接）、对话偏好。服务商预设提供接口格式；自己填地址的那一家
保留已存的那一种。

**即时生效（2026-11-25）**：这一页**没有保存按钮**。每一次改动本身就是一次写入
（`_persist_document`）：`config.patch` → 拿到回执之后才更新画面上的 revision，并按回执的
`activation` 说"已生效 / 下一回合生效 / 重启后生效"；CAS 冲突时草稿留在内存里、旁边显示
服务端当前值与逐字段差异。文本输入走 `editingFinished`（失焦 / 回车）——一次按键一次
PATCH 是不可接受的；下拉 / 勾选 / 按钮类改动当场写。连续改动**串行排队**（后一笔等前一笔
的回执），所以同一份文档不会被两笔写同时压在同一个 `expectedRevision` 上。

**密钥是唯一例外**：它写进系统钥匙串，不是"可撤销的编辑"，所以留一次显式动作
（页脚那枚「保存密钥」，只在密钥框里有内容时出现）。

**密钥**：API Key 仅通过既有 `SecretStore` 写入系统钥匙串，文档和启动配置只保存
`credentialRef`。钥匙串写入失败则拒绝写入，不回退到明文配置。
"""
from __future__ import annotations

import copy
import http.client
import select
import ssl
import _socket
import io
import logging
import math
import socket
import threading
from pathlib import Path
import time
import urllib.error
import urllib.request
import weakref
from typing import Any, Callable, Mapping

import shiboken6
from PySide6.QtCore import (
    QCoreApplication, QEvent, QPoint, QThread, QTimer, Qt, Signal, Slot,
)
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QPixmap

from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QMenu,
    QLabel,
    QLayout,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .ai_settings_client import (
    ACTIVATION_COPY,
    AUTO_PROTOCOL_ORDER,
    PAGE_EXECUTION,
    PAGE_MODELS,
    AiSettingsClient,
    AiSettingsError,
    Draft,
    SaveResult,
    normalize_base_url,
)

from . import (execution_page, human_error, model_caps, model_catalog, model_list,
               model_overview, offthread, probe_copy, provider_flow, settings_copy, theme)
from .ai_settings_merge import (
    AUTH_MODE_NONE,
    merge_initial_local_document,
    merge_loaded_local_document,
)
from .ai_settings_writer import bare_failure as _bare_failure
from .ai_settings_writer import writer_for
from .settings_rows import (
    SettingsGroup, SettingsRow, height_batch, settings_scroll, sync_height,
)
from .settings_sections import ModelFactsEditor
from .settings_visual import (
    SHORT_WIDTH, SettingsCheck, SettingsCombo, SettingsLineEdit, column,
)
from .provider_flow import AxisPinnedBar, ModelFlowPage, SafeElideLabel

log = logging.getLogger(__name__)

PAGE_TITLES = ((PAGE_MODELS, "模型与连接"), (PAGE_EXECUTION, "对话偏好"))

#: 「模型」页详情列的组与行序（与页面组装同源）。主从任务流为：左侧供应商列表 →
#: 右侧供应商详情（模型列表 → 当前模型能力与上下文 → 连接与密钥）。
#: 「测试连接」固定在详情头右侧，不进组内重复一行。
CAPABILITIES_GROUP_TITLE = "当前模型能力与上下文"
CONNECTION_KEYS_GROUP_TITLE = "连接与密钥"
CONNECTION_LABEL_TITLE = "供应商名称"

MODEL_LAYOUT = (
    (settings_copy.MODEL_GROUP_MODELS, (settings_copy.MODEL_MODELS_TITLE,)),
    (CAPABILITIES_GROUP_TITLE, (settings_copy.MODEL_FACTS_TITLE,)),
    (CONNECTION_KEYS_GROUP_TITLE,
     (CONNECTION_LABEL_TITLE,
      settings_copy.MODEL_PROVIDER_TITLE,
      settings_copy.MODEL_BASE_URL_TITLE,
      settings_copy.MODEL_PROTOCOL_TITLE,
      settings_copy.MODEL_AUTH_TITLE,
      settings_copy.MODEL_KEY_TITLE,
      settings_copy.MODEL_VERIFY_TITLE)),
)

#: 行内下拉的最大宽（与 `settings_visual.SHORT_WIDTH` 同一档：够读一档，不按最长候选撑列）
ROW_CONTROL_WIDTH = SHORT_WIDTH

#: 服务商预设：显示名 → (接口格式, 默认地址)。格式为空 = 自定义（才显示「接口格式」那一行）。
PROVIDER_PRESETS = (
    ("DeepSeek", "openai_chat", "https://api.deepseek.com/v1"),
    ("OpenAI", "openai_chat", "https://api.openai.com/v1"),
    ("Anthropic", "anthropic_messages", "https://api.anthropic.com/v1"),
    ("Gemini", "gemini_generate_content", "https://generativelanguage.googleapis.com/v1beta"),
    ("自定义", "", ""),
)

#: 「接口格式」下拉的（值，文案）顺序与规格 §1.2 组 1 逐字一致。
PROTOCOL_ITEMS = (
    ("openai_chat", "OpenAI 兼容"),
    ("anthropic_messages", "Anthropic"),
    ("gemini_generate_content", "Gemini"),
    ("openai_responses", "OpenAI Responses"),
)

#: 「认证方式」下拉的（写进连接文档的值, 上屏文案）。值是与 Rust 侧 `AuthMode` 同一组拼写；
#: **缺省那一种不写进文档**——"没有这一格"逐字就是一整句 `bearer`（与 `fishSchool` 同一条
#: 规则：校验器不补默认值，读回来逐字相同）。文案取自 `settings_copy.MODEL_AUTH_ITEMS`。
AUTH_MODE_DEFAULT = "bearer"
AUTH_MODE_CHOICES = tuple(zip((AUTH_MODE_DEFAULT, AUTH_MODE_NONE),
                              settings_copy.MODEL_AUTH_ITEMS))


#: 下拉上那句"静态说明"存在哪个属性里（tooltip = 说明 + 当前值，一处合成）。
_COMBO_NOTE = "comboNote"


def _cap_combo(combo: QComboBox) -> QComboBox:
    """输入控件的最小宽由**一档能用的宽度**给，不由最长的那条候选值给（W69）。

    下拉的 `minimumSizeHint().width()` 是"最宽的那一项 + 箭头"（实测三态那几枚 283px、
    协议那枚 335px），布局按它给列要最小宽 ⇒ 整页被顶宽、页内右列只能横滚。用户看不到
    的东西不该决定列宽：这里把横向 sizeHint 让出去（`Ignored`），只留一个够读一档的最小
    宽。

    代价是当前值在窄列里会被**裁**（`QComboBox` 自己不画省略号）。所以当前值另给两个
    出口：下拉列表（每一条都完整、键盘可选）与 tooltip / 无障碍名里的全文——与
    `readonly_fact.ElidedFact` 对路径那类信息同一条口径：看得见的可以是截断的，但
    "全文在哪儿读"必须有确定答案。
    """
    combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
    combo.setMinimumWidth(max(120, combo.fontMetrics().averageCharWidth() * 10))
    # 调用方可能先写了一句静态说明：它变成 tooltip 的第一段（见 `_combo_note`）。
    note = combo.toolTip()
    if note:
        combo.setProperty(_COMBO_NOTE, note)

    def _sync_value(*_ignored) -> None:
        value = combo.currentText()
        combo.setAccessibleName(value)
        static = combo.property(_COMBO_NOTE) or ""
        combo.setToolTip(f"{static}\n\n当前：{value}" if static and value else (static or value))

    combo.currentTextChanged.connect(_sync_value)
    _sync_value()
    combo.updateGeometry()
    return combo


def _fit(control: QWidget) -> QWidget:
    """行内控件：横向 `Preferred`（按自己算出的宽度），封顶 `ROW_CONTROL_WIDTH`。

    行结构里文案列拿 stretch、控件列是 0，所以控件拿到的是自己的 sizeHint（封顶在 280）。
    规格 §1.0 第 3 条就是这一档：单行控件在右侧，整宽控件才占一整行（见 `_stacked`）。
    """
    control.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
    control.setMaximumWidth(ROW_CONTROL_WIDTH)
    return control


def _readable_combo(combo: QComboBox) -> QComboBox:
    """行内下拉：先接 `_cap_combo` 那套 tooltip/无障碍口径，再按行结构量宽度。

    `_cap_combo` 把横向策略让成 `Ignored`——那是在旧的 `field()` 里（控件拿 3 份
    stretch）才成立的做法；行结构里「Ignored」会让下拉被压到自己的最小宽（120），长项
    当场被裁。所以尺寸这一半交给 `_fit`，`_cap_combo` 只留 tooltip 与最小宽。
    """
    _cap_combo(combo)
    return _fit(combo)


def _stacked(control: QWidget) -> QWidget:
    """整宽控件：占满自己那一行（`SettingsRow` 据此把它放到文案下面）。

    `SettingsRow` 只认 `Expanding` / `MinimumExpanding` 这两种横向策略为"整宽控件"，
    行结构与它之间就靠这一条约定——所以设策略这件事必须在一处做。
    """
    control.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    return control


_BRAND_AVATAR_PNG = Path(__file__).resolve().parent / "k32_ui" / "assets" / "avatar" / "idle-bust.png"
_BRAND_PIX_CACHE: dict[int, QPixmap] = {}


def _brand_avatar_pixmap(size: int) -> QPixmap:
    """既有肥鱼品牌头像（K32 同款 idle-bust），静态圆裁切 + 细环；无定时器、不随状态闪动。"""
    if size in _BRAND_PIX_CACHE:
        return _BRAND_PIX_CACHE[size]
    dpr = 2.0
    out = QPixmap(int(size * dpr), int(size * dpr))
    out.setDevicePixelRatio(dpr)
    out.fill(Qt.GlobalColor.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    from PySide6.QtCore import QRectF
    box = QRectF(1.5, 1.5, size - 3, size - 3)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(theme.SURFACE_HOVER))
    p.drawEllipse(box)
    src = QPixmap(str(_BRAND_AVATAR_PNG))
    if not src.isNull():
        path = QPainterPath()
        path.addEllipse(box)
        p.save()
        p.setClipPath(path)
        scaled = src.scaled(int(box.width() * dpr), int(box.height() * dpr),
                            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                            Qt.TransformationMode.SmoothTransformation)
        p.drawPixmap(box, scaled, QRectF(scaled.rect()))
        p.restore()
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.setPen(QPen(QColor(theme.LINE_STRONG), 1.0))
    p.drawEllipse(box)
    p.end()
    _BRAND_PIX_CACHE[size] = out
    return out


def _sync_separators(rows, separators) -> None:
    """组内发丝线只画在**两个都看得见**的相邻行之间。

    「接口格式」那一行只在服务商=自定义时出现；行藏了、线还留着，就在「接口地址」与它后面
    那条线之间并排留下两条 1px——那不是"组内 N-1 条"，是画错了。

    参数是"行表 + 线表"而不是一个组：组 1 那四行住在组级折叠区里（`group.rows` 只有常显
    的那一行），组自己的线表是空的，这一页必须把折叠区里那四行自己排的线交进来。
    """
    for index, separator in enumerate(separators):
        separator.setVisible(not rows[index].isHidden() and not rows[index + 1].isHidden())


def _workspace_id_of(document: Mapping[str, Any] | None) -> str:
    """文档里那个工作区身份（没有就是空串）。"""
    workspace = (document or {}).get("workspace")
    if not isinstance(workspace, Mapping):
        return ""
    return str(workspace.get("workspaceId") or "")


def _workspace_moved_note(previous: str, current: str) -> str:
    """换了工作区之后状态行补的那一句：**点名前后两个 id**，并说清旧记忆的去向。

    这里不去查"旧 id 下到底有几条记忆"：这一页没有记忆读取面（`memory.query` 那条连接
    在记忆页），在这里编一句"已经帮你搬过来了"就是假话。能确定的两件事照实说——什么都没
    删，以及怎么让它再出现。
    """
    if not previous or not current or previous == current:
        return ""
    return (
        f"；工作区身份 {previous} → {current}：旧工作区里记住的内容没有被删除，"
        "但它现在不属于这一页——把路径改回旧目录就能再看到。"
    )


def _model_switched_note(document: Mapping[str, Any] | None, previous: str) -> str:
    """换默认模型之后补的那一句：点名新模型 + 说清什么时候生效 + 这一轮不受影响。

    换默认不是危险动作（可逆、代价低），所以**不弹确认**（规格 §5）；但一句话都不说
    就等于让用户猜它什么时候起作用。
    """
    reference = (document or {}).get("assistantModelRef")
    if not isinstance(reference, Mapping):
        return ""
    current = str(reference.get("modelId") or "").strip()
    if not current or not previous or current == previous:
        return ""
    return (f"；已切换默认模型为「{current}」——下一轮提问生效"
            "（正在进行的这一轮不受影响）")


def _commit_text(result: SaveResult, *, reason: str = "", extra: str = "") -> str:
    """一次提交的回执 → 用户读到的那一句话（生效时机只有 `ACTIVATION_COPY` 一处）。

    `reason` 是这次改动**自己**的那句话（"已保存：「x」加进这一家了"）。给了它就由它承担
    解释义务（它本来就写着什么时候生效），没给才退回"已保存 · 生效时机"那一句。
    """
    replay = settings_copy.MODEL_SAVED_REPLAYED if result.replayed else ""
    note = ACTIVATION_COPY.get(result.activation, "")
    if reason:
        return f"{reason}{replay}{extra}"
    head = settings_copy.MODEL_SAVED_NOTE.format(note=note) if note else settings_copy.MODEL_SAVED
    return f"{head}{replay}{extra}"


#: 读/写进行中的状态行文案（页面 pending 可见；完成后被回执/失败句替换）。
_LOADING_TEXT = "正在读取设置…"
_SAVING_TEXT = "正在保存…"
_PROBE_RETRY_FETCH = "重试获取模型"
_PROBE_RETRY_TEST = "重试测试"
_CONNECTION_SWITCHED_MODEL = "已切换到「{connection}」，默认模型是「{model}」"
_CONNECTION_SWITCHED_NO_DEFAULT = "已切换到「{connection}」，这一家还没选默认模型"
_KEY_FIELD_ESC_HINT = "Esc 回到模型列表"

#: 冲突摘要里的字段根名 → 用户语言（不把 `connections[0].baseUrl` 这种内部路径端上屏）。
_DIFFERENCE_LABELS = {
    "connections": "服务商或模型列表",
    "assistantModelRef": "默认模型",
    "sessionModelRefs": "会话模型",
    "workspace": "工作区",
    "execTier": "允许助手动手",
    "approvalMode": "确认方式",
    "webSearch": "联网搜索",
    "persona": "助手人设",
}


def _connection_switch_text(connection: str, model_id: str, *, saved: bool = False) -> str:
    text = (_CONNECTION_SWITCHED_MODEL.format(connection=connection, model=model_id)
            if model_id else _CONNECTION_SWITCHED_NO_DEFAULT.format(connection=connection))
    return f"已保存：{text}" if saved else text


def _conflict_text(result: SaveResult) -> str:
    differences = list(getattr(result, "differences", ()) or ())
    if not differences:
        return settings_copy.MODEL_CONFLICT
    labels: list[str] = []
    for difference in differences[:3]:
        path = str(getattr(difference, "path", "") or "")
        root = path.split("[", 1)[0].split(".", 1)[0]
        label = _DIFFERENCE_LABELS.get(root, "别的设置项")
        if label not in labels:
            labels.append(label)
    more = f" 等 {len(differences)} 项" if len(differences) > 3 else ""
    return f"别人的修改已经生效（{'、'.join(labels)}{more}）；你的改动没被写进去，还留着。"


def _run_settings_job(work: Callable[[], Any], ticket: tuple, port, what: str) -> None:
    """worker 主体：只算 `work()`，把纯数据/失败交回 GUI 线程；不碰 Qt。"""
    try:
        result = work()
    except Exception as exc:  # noqa: BLE001 - 失败原因必须回显，不许静默
        offthread.deliver(port, (ticket, None, _bare_failure(exc)), what=what)
    else:
        offthread.deliver(port, (ticket, result, None), what=what)



class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """不跟随重定向：与原实现的手动重定向策略一致，3xx 以原状态码抛 `HTTPError`。"""

    def http_error_300(self, req, fp, code, msg, headers):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)

    http_error_301 = http_error_302 = http_error_303 = http_error_304 = http_error_300
    http_error_305 = http_error_306 = http_error_307 = http_error_308 = http_error_300


# 三种协议候选的列表与推理各有既有 5 秒上限；总兜底至少覆盖完整尝试，
# 不能用测试等待时长反向压缩产品的正常响应与自动发现空间。
_PROBE_TOTAL_BUDGET_S = 35.0


def _close_probe_socket(sock) -> None:
    """跨线程中止阻塞 socket：先 best-effort shutdown，再 C 层幂等 close（不碰 Python _io_refs）。"""
    try:
        _socket.socket.shutdown(sock, socket.SHUT_RDWR)
    except Exception:  # noqa: BLE001 - 未 connect 或已关闭时 shutdown 失败属正常
        pass
    try:
        _socket.socket.close(sock)
    except Exception:  # noqa: BLE001 - C 层 _socket.close 对同一对象幂等
        pass


def _probe_open_tcp_socket(address, timeout, source_address, ctx):
    """自建 TCP 连接：DNS 有总预算兜底；原始 socket 在 `connect()` **之前**注册给看门狗。"""
    host, port = address
    done = threading.Event()
    box: dict[str, Any] = {}

    def _resolve() -> None:
        try:
            box["res"] = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
        except Exception as exc:  # noqa: BLE001 - 记录解析异常交回探测线程分类
            box["err"] = exc
        finally:
            done.set()

    # DNS 阻塞在原生解析器里无法被 socket close 打断：放到只持纯数据的小守护线程里，
    # 探测线程按剩余预算/取消限时等待，超时或取消立即返回，不等解析器。
    threading.Thread(target=_resolve, name="assistant-probe-dns", daemon=True).start()
    thread_deadline = ctx["thread_deadline"]
    while not done.wait(0.02):
        if ctx["is_cancelled"]():
            raise urllib.error.URLError("cancelled")
        if time.monotonic() >= thread_deadline:
            raise TimeoutError()
    if "err" in box:
        if ctx["is_cancelled"]():
            raise urllib.error.URLError("cancelled")
        raise box["err"]
    infos = box.get("res") or ()

    last_exc: Exception | None = None
    for af, socktype, proto, _canon, sa in infos:
        if ctx["is_cancelled"]():
            raise urllib.error.URLError("cancelled")
        rem = thread_deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError()
        sock = socket.socket(af, socktype, proto)
        with ctx["lock"]:
            ctx["active_sockets"][sock] = ctx["flags"]
            ctx["call_sockets"].append(sock)
        try:
            sock.settimeout(max(0.05, min(float(timeout), rem)))
            if source_address:
                sock.bind(source_address)
            sock.connect(sa)
        except OSError as exc:
            with ctx["lock"]:
                ctx["active_sockets"].pop(sock, None)
            try:
                sock.close()
            except Exception:  # noqa: BLE001
                pass
            if ctx["is_cancelled"]() or ctx["flags"]["cancel_closed"]:
                raise urllib.error.URLError("cancelled") from None
            if ctx["flags"]["timeout_closed"] or isinstance(exc, TimeoutError):
                raise TimeoutError() from None
            last_exc = exc
            continue
        return sock

    if last_exc is not None:
        raise last_exc
    raise OSError("getaddrinfo returns an empty list")


def _probe_tcp_connect(conn) -> None:
    ctx = conn._probe_ctx
    stage_deadline = (ctx.get("flags") or {}).get("deadline") or ctx["thread_deadline"]
    rem = max(0.05, stage_deadline - time.monotonic())
    sock = _probe_open_tcp_socket((conn.host, conn.port), rem, conn.source_address, ctx)
    conn.sock = sock
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError as e:
        if e.errno != socket.ENOPROTOOPT:
            raise
    if conn._tunnel_host:
        conn._tunnel()


class _TrackedHTTPConnection(http.client.HTTPConnection):
    def connect(self):
        _probe_tcp_connect(self)


class _TrackedHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        _probe_tcp_connect(self)
        server_hostname = self._tunnel_host if self._tunnel_host else self.host
        ctx = self._probe_ctx
        raw = self.sock
        # 先不自动握手拿到 SSLSocket 并替换登记表项，再显式握手：TLS 握手阶段也在看门狗跟踪内
        ssl_sock = self._context.wrap_socket(
            raw, server_hostname=server_hostname, do_handshake_on_connect=False)
        with ctx["lock"]:
            ctx["active_sockets"].pop(raw, None)
            ctx["active_sockets"][ssl_sock] = ctx["flags"]
            ctx["call_sockets"].append(ssl_sock)
        self.sock = ssl_sock
        rem = max(0.05, ctx["flags"]["deadline"] - time.monotonic())
        ssl_sock.settimeout(rem)
        ssl_sock.do_handshake()


def _tracked_open(handler, ctx, conn_cls, req, **kw):
    def fac(host, **k):
        c = conn_cls(host, **k)
        c._probe_ctx = ctx
        ctx["conns"].append(c)
        return c

    return urllib.request.AbstractHTTPHandler.do_open(handler, fac, req, **kw)


class _ProbeHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, ctx):
        super().__init__()
        self._ctx = ctx

    def do_open(self, http_class, req, **kw):
        return _tracked_open(self, self._ctx, _TrackedHTTPConnection, req, **kw)


class _ProbeHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, ctx):
        super().__init__()
        self._ctx = ctx

    def do_open(self, http_class, req, **kw):
        return _tracked_open(self, self._ctx, _TrackedHTTPSConnection, req, **kw)


class _ProbeThread(QThread):
    """在独立线程跑模型探测；`result_ready` 排队信号把结果投回 GUI 线程。

    worker 帧不持有窗口对象；`_ProbeThread` 强引用由 `_LIVE_PROBES` 持有到 `wait()` 确认
    OS 线程完全退出之后才在 GUI 线程摘掉，C++ `QThread` 也在 GUI 线程销毁。
    """

    result_ready = Signal(object, object)

    def __init__(self, probe, target, parent=None, *, token=None):
        super().__init__(parent)
        self._probe = probe
        self._target = target
        self.token = token
        self.cancelled = threading.Event()
        # finished 经 QueuedConnection 在 GUI 线程（本 QThread 的线程亲和性所在）执行 _retire。
        self.finished.connect(self._retire, Qt.ConnectionType.QueuedConnection)

    def start(self, *args, **kwargs):
        """登记之后再启动：线程一旦跑起来，窗口随时可能已经不是它的持有者。"""
        _install_exit_hook()
        _LIVE_PROBES.add(self)
        super().start(*args, **kwargs)

    def _retire(self):
        """GUI 线程：先确认 OS 线程退出再摘登记表，并在 GUI 线程销毁 C++ QThread。

        Qt 的 `finished` 信号在线程执行结束前发出（此刻 `wait(0)` 仍可能为 False），
        早摘强引用会让窗口已无引用时最后一个 Python 引用落在线程收尾段上。
        """
        if not self.wait(0):
            QTimer.singleShot(100, self, self._retire)
            return
        _LIVE_PROBES.discard(self)
        self.deleteLater()

    def run(self):
        """worker 主体：纯 Python HTTP 探测（worker 线程零 Qt 对象、零 Qt 事件循环）。

        原实现在 worker 建 `QNetworkAccessManager`/`QTimer`/`QEventLoop` 并接 Python 槽；
        在 worker 析构带 Python 槽的对象（或手动派发 DeferredDelete）会同时持 Qt 连接锁
        并等 GIL，与 GUI 线程「持 GIL 调 disconnect/setStyleSheet 等 Qt 锁」构成 AB-BA
        死锁，交错销毁还会破坏 Qt 连接表与堆（后续任意 QThread 分配处 AV）。

        这里用 `urllib` + 纯 Python 看门狗线程；整次探测共享一个 `thread_deadline` 总预算
        （多个 protocolCandidates 与列表/推理请求共用剩余预算，不每次 open_url 重置），
        connect/DNS/隧道/TLS/read 各阶段 socket 都在阻塞前登记给看门狗。
        """
        thread_deadline = time.monotonic() + float(_PROBE_TOTAL_BUDGET_S)
        ctx: dict[str, Any] = {
            "conns": [],
            "call_sockets": [],
            "active_sockets": {},
            "flags": {},
            "lock": threading.Lock(),
            "thread_deadline": thread_deadline,
            "is_cancelled": self.cancelled.is_set,
        }
        opener = urllib.request.build_opener(
            _NoRedirectHandler(),
            _ProbeHTTPHandler(ctx),
            _ProbeHTTPSHandler(ctx),
        )

        def _watch() -> None:
            lock = ctx["lock"]
            while not stop_watch.wait(0.02):
                cancelled = self.cancelled.is_set()
                now = time.monotonic()
                with lock:
                    batch = list(ctx["active_sockets"].items())
                for s, fl in batch:
                    if cancelled:
                        fl["cancel_closed"] = True
                    elif now >= fl["deadline"]:
                        fl["timeout_closed"] = True
                    else:
                        continue
                    _close_probe_socket(s)

        def open_url(request, timeout):
            if self.cancelled.is_set():
                raise urllib.error.URLError("cancelled")
            now = time.monotonic()
            remaining = thread_deadline - now
            if remaining <= 0:
                raise TimeoutError()
            limit = min(float(timeout), remaining)
            flags = {
                "deadline": now + limit,
                "cancel_closed": False,
                "timeout_closed": False,
            }
            ctx["conns"] = []
            ctx["call_sockets"] = []
            ctx["flags"] = flags
            try:
                raw = opener.open(request, timeout=limit)
                try:
                    probe_sock = ctx["call_sockets"][-1] if ctx["call_sockets"] else None
                    if (probe_sock is not None and not raw.chunked
                            and not isinstance(probe_sock, ssl.SSLSocket)):
                        # 非阻塞 read1 切片：每 50ms 查一次 cancelled 与总 deadline，取消后由本
                        # worker 线程自己在 finally 关连接——不跨线程 close socket（跨线程 close
                        # 在并发 recv 下会撞内核 socket 锁/_io_refs 推迟关闭，导致线程永不退出）。
                        probe_sock.setblocking(False)
                        try:
                            buf = bytearray()
                            remaining = raw.length
                            while remaining is None or remaining > 0:
                                if self.cancelled.is_set():
                                    raise urllib.error.URLError("cancelled")
                                if time.monotonic() >= flags["deadline"]:
                                    raise TimeoutError()
                                rlist, _, _ = select.select([probe_sock], [], [], 0.05)
                                chunk = raw.fp.read1(
                                    min(65536, remaining) if remaining is not None else 65536)
                                if chunk:
                                    buf.extend(chunk)
                                    if remaining is not None:
                                        remaining -= len(chunk)
                                    continue
                                if rlist:
                                    if remaining is not None:
                                        raise http.client.IncompleteRead(bytes(buf), remaining)
                                    break
                            data = bytes(buf)
                        finally:
                            probe_sock.setblocking(True)
                    else:
                        data = raw.read()
                finally:
                    raw.close()
            except Exception as exc:
                with ctx["lock"]:
                    for s in ctx["call_sockets"]:
                        ctx["active_sockets"].pop(s, None)
                if flags["cancel_closed"] or self.cancelled.is_set():
                    raise urllib.error.URLError("cancelled") from None
                if isinstance(exc, urllib.error.HTTPError):
                    try:
                        exc.close()
                    except Exception:  # noqa: BLE001
                        pass
                    raise
                timed_out = (
                    flags["timeout_closed"]
                    or isinstance(exc, TimeoutError)
                    or isinstance(getattr(exc, "reason", None), TimeoutError)
                )
                if timed_out:
                    raise TimeoutError() from None
                raise urllib.error.URLError("network error") from None
            finally:
                with ctx["lock"]:
                    for s in ctx["call_sockets"]:
                        ctx["active_sockets"].pop(s, None)
                # M2：在 owning worker 线程显式关闭本阶段所有连接（含 HTTPError 分支）
                for c in ctx["conns"]:
                    try:
                        c.close()
                    except Exception:  # noqa: BLE001
                        pass

            if self.cancelled.is_set():
                raise urllib.error.URLError("cancelled")
            return io.BytesIO(data)

        stop_watch = threading.Event()
        watcher = threading.Thread(
            target=_watch, name="assistant-probe-watch", daemon=True)
        watcher.start()
        target = dict(self._target, _probe_opener=open_url, _probe_cancelled=self.cancelled.is_set)
        try:
            result = self._probe(target)
        except Exception:  # noqa: BLE001 - 不把可能带凭据的异常交给 UI
            result = "没测通：这次没能完成测试"
        finally:
            stop_watch.set()
            watcher.join(timeout=2.0)
            target.clear()
            self._target.clear()
        if not self.cancelled.is_set():
            self.result_ready.emit(result, self.token)

#: 还在跑的探测线程（模块级强引用 = "这条线程活到什么时候"的唯一持有者）。
#:
#: **为什么不用 Qt 父子关系**：线程曾以设置窗为 Qt 父对象，于是窗口被
#: `deleteLater` 拆掉时，`~QObject` 顺手删掉一个仍在跑的 `QThread`——Qt 6.11 的
#: `QThread::~QThread` 见线程仍在跑就 `qFatal`，整个进程 abort（0xC0000409），
#: 没有 Python 异常、没有日志。而窗口析构 / 父对象析构 / 应用退出都不走
#: `closeEvent`（关窗也只发取消、不等线程退出），这些路径都带不走登记表里的线程。改成
#: "窗口不拥有线程、登记表拥有线程"之后，窗口怎么死都不会带走一条活线程。
_LIVE_PROBES: set[_ProbeThread] = set()


def shutdown_live_probes(wait_ms: int = 2000) -> int:
    """取消并等待所有仍在跑的探测线程，返回**没等到**的个数。

    给测试收口与退出路径用（与 `MovieLibrary._shutdown_live_for_tests` 同族防线）。
    这里不做"假装收干净"：等不到就如实报数——线程还在跑这件事本身是进程级的
    约束（`QThread::~QThread` 见到活线程直接 `qFatal`），不能靠返回值粉饰。
    """
    end = time.monotonic() + max(0, int(wait_ms)) / 1000.0
    threads = list(_LIVE_PROBES)
    for thread in threads:
        thread.cancelled.set()
    pending = 0
    for thread in threads:
        if not shiboken6.isValid(thread):
            _LIVE_PROBES.discard(thread)
            continue
        rem_ms = max(0, int((end - time.monotonic()) * 1000))
        if thread.wait(rem_ms):
            _LIVE_PROBES.discard(thread)
        else:
            pending += 1
    return pending


#: 退出路径只接一次：`aboutToQuit` 允许多次 connect，重复接就是同一个退出收口跑多遍
_EXIT_HOOK_CONNECTED = False


def _shutdown_for_app_exit(wait_ms: int = 3000) -> list[threading.Thread]:
    """`aboutToQuit`（DirectConnection，GUI 线程）收口：共享预算等待后仍活的线程交给非 daemon keeper 钉住。

    keeper 线程持强引用直到目标 OS 线程 `wait()` 返回（退出）；Python 解释器在清模块全局
    之前会先等非 daemon 线程退出，因此即使清理 `_LIVE_PROBES` 也不会把仍在跑的 `QThread`
    交给 `~QThread`（避免 0xC0000409）。返回创建的 keeper 列表（测试可观测）。
    """
    end = time.monotonic() + max(0, int(wait_ms)) / 1000.0
    threads = list(_LIVE_PROBES)
    for thread in threads:
        thread.cancelled.set()
    for thread in threads:
        if not shiboken6.isValid(thread):
            continue
        rem_ms = max(0, int((end - time.monotonic()) * 1000))
        thread.wait(rem_ms)

    still: list[_ProbeThread] = []
    for thread in list(_LIVE_PROBES):
        if not shiboken6.isValid(thread):
            _LIVE_PROBES.discard(thread)
            continue
        if thread.isRunning() or not thread.wait(0):
            still.append(thread)

    keepers: list[threading.Thread] = []
    if still:
        held = list(still)

        def _keep_until_done(items=held) -> None:
            for obj in items:
                try:
                    obj.wait()
                except Exception:  # noqa: BLE001 - 退出路径不抛异常
                    pass

        kt = threading.Thread(
            target=_keep_until_done, name="assistant-probe-exit-keeper", daemon=False)
        kt.start()
        keepers.append(kt)
    return keepers


def _install_exit_hook() -> None:
    """把 `_shutdown_for_app_exit` 挂到应用退出信号上（第一次起探测线程时接一次）。

    **为什么必须挂**：窗口被 `deleteLater` 拆掉、父对象析构、`app.exec()` 返回这三条
    路径不经过用户关窗取消或取消后线程尚未退出；线程没有 Qt 父
    对象、只由 `_LIVE_PROBES` 强引用持有，解释器收尾清模块全局时把它交给仍在跑的
    `~QThread` → `qFatal`（0xC0000409，无异常、无日志）。`aboutToQuit` 是这条路径上
    进程级唯一还活着的入口。

    **为什么是 DirectConnection**：接线发生在 GUI 线程（按钮按下去那一刻），emit 线程
    同步收口正是要的时机；auto 连接在没有 Qt 事件循环的上下文里会退化成 queued，槽
    永远不跑（与 `pet/frameseq_clip._hook_about_to_quit` 同一理由）。

    **为什么不用 `UniqueConnection` 去重**：它只对 QObject 成员函数指针生效，连普通
    函数时 Qt 打一条 `unique connections require a pointer to member function` 警告
    并**丢弃整条连接**（issue #408：`receivers()==0`，收口看着接上、其实是死的）。
    所以去重只能靠上面那个模块级布尔量。

    `instance()` 为 `None`（还没有 QApplication 的上下文）时跳过：没有应用就没有退出
    信号，这不是错误。
    """
    global _EXIT_HOOK_CONNECTED
    if _EXIT_HOOK_CONNECTED:
        return
    app = QCoreApplication.instance()
    if app is None:
        return
    app.aboutToQuit.connect(_shutdown_for_app_exit, Qt.ConnectionType.DirectConnection)
    _EXIT_HOOK_CONNECTED = True


class _SettingsStatus(QLabel):
    """模型页钉住状态行：成功回执 4.5 秒自动消散；警告/失败/待写状态常显直到下一次变化。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._ok_timer = QTimer(self)
        self._ok_timer.setSingleShot(True)
        self._ok_timer.timeout.connect(self._expire_ok)

    def _expire_ok(self) -> None:
        if (self.property("tone") or "") == "ok" and self.text():
            self.setText("", tone="")

    def setText(self, text, *, tone=""):  # noqa: N802
        if (self.property("tone") or "") != tone:
            self.setProperty("tone", tone)
            self.style().unpolish(self)
            self.style().polish(self)
        super().setText(text)
        wanted = bool(text)
        # `isHidden()` 说的是"这一句自己有没有被藏起来"，取反才是当前显隐状态。
        flipped = self.isHidden() == wanted
        self.setVisible(wanted)
        if tone == "ok" and wanted:
            self._ok_timer.start(4500)
        else:
            self._ok_timer.stop()
        if flipped:
            # 显隐改变本行高度：父布局缓存了上一次 sizeHint，当场沿父链结算一次。
            sync_height(self)


class AiSettingsWindow(QDialog):
    """两页的独立设置窗。"""

    models_saved = Signal()
    saved = Signal()

    def __init__(
        self,
        client: AiSettingsClient,
        *,
        session_id: str | None = None,
        config: Any = None,
        probe: Callable[[dict], Any] | None = None,
        extra_pages: list[tuple[str, Any]] | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setObjectName("ai-settings-window")
        self.setWindowTitle("AI 与助手")
        self.resize(720, 520)
        self._client = client
        self._config = config
        self._probe = probe
        self._probe_thread = None
        self._probe_closing = False
        self._probe_purpose = "test"
        self._probe_serial = 0
        self._auto_discover_done = False
        self._drafts: dict[str, Draft] = {}
        #: 盘上那一份（最后一次读到的 / 最后一次提交回执给的）。判"这一笔到底改没改"只能
        #: 拿它比：草稿是用户的编辑缓冲，它本来就先于盘上那份（新增的模型直接落在草稿里，
        #: 与草稿比永远相等 ⇒ 一个字节都写不出去）。
        self._persisted: dict[str, dict] = {}
        # 「模型与连接」页的能力声明状态（H0-W63）。三份都是**这一页的**草稿：
        self._loaded_model_id = ""
        #: 每条连接记住的能力编辑目标（按 connectionId 记账；只切目标不改默认模型）。
        self._edit_model_by_connection: dict[str, str] = {}
        self._edit_target_id = ""
        self._conflict = None
        self._status_conn_id = ""
        self._conflict_conn_id = ""
        self._conflict_message = ""
        self._conflict_display_text = ""
        self._conflict_tone = "fail"
        self._write_conn_by_ticket: dict = {}
        self._pending_save_text_by_ticket: dict = {}
        self._loading = False
        # 模型文档写盘的串行队列由独立的存活控制器持有（`ai_settings_writer`）：窗口只提交
        # 已捕获的完整快照，关窗/销毁不会带走排队中的下一笔。
        self._writer = writer_for(config, getattr(client, "connection", None) or client)
        self._writer.attach(self, config=config)
        self._local_edit_seq = 0
        self._edit_generation = 0
        self._deferred_write = False
        self._deferred_reason = ""
        self._deferred_force = False
        self._reload_waiting_writer = False
        self._reload_started_loaded = False
        self._reload_started_edit_seq = 0
        self._reload_started_persisted: dict[str, Any] = {}
        self._reload_started_form: dict[str, Any] = {}
        self._reload_started_key_text = ""
        self._reload_started_credential_ref = ""
        self._reload_local_pending = False
        self._local_added_connections: set[str] = set()
        #: 对话偏好那一页的一次写入（与模型写分开记账；同一份执行文档同样串行）。
        self._workspace_writing = False
        self._workspace_queued: tuple[str, bool] | None = None
        self._workspace_inflight: dict[str, Any] | None = None
        #: 后台任务统一结局落点（`offthread.ResultPort`）：worker 只拿投递口，GUI 线程收。
        self._port_host = offthread.ResultPort(self)
        self._port_host.posted.connect(self._on_job_posted, Qt.ConnectionType.QueuedConnection)
        self._job_seq = 0
        self._inflight_jobs: set[int] = set()
        #: 整页重读的代次：两次 reload 并发时只让最后一次回执落地。
        self._load_generation = 0
        #: 草稿代次：reload 换代后，还在路上的对话偏好写盘回执不得覆盖新文档。
        self._draft_epoch = 0
        self._load_pending = False
        self._page_loaded = False
        self._auto_discover_after_load = False
        self._pending_status_text = ""
        self._status_before_load: tuple[str, str] = ("", "")
        #: 探测触发的发现写盘在后台时，「远端读取回执」留到写盘收口再与成败合成；
        #: 它绑定真正包含这次合并的写入票据，别的写入回执不能消费它。
        self._probe_pending_context: dict[str, Any] | None = None
        self._probe_binding: dict[str, Any] | None = None
        self._last_discovery_ticket: int | None = None
        self._last_discovery_adopted = False
        # 窗口数值打完了才写盘：打字期间 `ModelFactsEditor.edited` 每个键都发，这里只记
        # "有一笔合法的改动等写入"（填坏了它不置位，见 `_on_facts_commit`）。
        self._facts_pending = False
        # 最近一次 `merge_discovered_models` 的结果：已有模型 facts 真变化的模型数，以及
        # 这次合并是否发起了写盘（`_probe_result` 据此区分「无变化」与「写入失败/冲突」，
        # 并给准确回执）。
        self._last_discovery_updated = 0
        self._last_discovery_attempted = False
        # 模型文档读不到时不做自动发现（见 `showEvent`）：没有那一条连接就发请求，
        # 只会得到一句"这个地址不像网址"，把"读不到设置"这条真原因顶掉。
        self._models_unreadable = False
        #: 读盘回执落地前页面也有一份可用的占位身份/凭据引用（不叫用户还没读完就崩）。
        self._connection_id = "conn:default"
        self._credential_ref = ""

        layout = column(self, spacing=0)
        self.tabs = QTabWidget(self)
        self.tabs.setObjectName("ai-settings-tabs")
        layout.addWidget(self.tabs, 1)

        # 模型页的详情头、状态反馈条与密钥动作页脚由 `_build_models_page` 自己钉住。
        self._build_models_page()
        self._build_execution_page()
        # W15-D4：技能页与 MCP 页从这条缝进来（`pet/assistant/agent_pages.py` 装配）。
        # 参数化而不是直接 import：这一页不知道自己有几页，页面归属由调用方决定，
        # 于是"再加一页"不需要动这里的任何一行判据。`None` = 只有原来那两页，
        # 与这条缝存在之前逐字节一致。
        self.extra_pages: list[tuple[str, Any]] = []
        for title, widget in list(extra_pages or []):
            holder = getattr(widget, "widget", widget)
            self.tabs.addTab(holder, title)
            self.extra_pages.append((title, widget))
        self.reload()

    # ------------------------------------------------------------------ 基建
    def _scroll_page(self, namespace: str) -> tuple[QScrollArea, QWidget, QVBoxLayout]:
        """一页的滚动区 / 内容控件 / 内容布局（**不装进页签**）。

        模型页要在这块滚动区**下面**再摆一条钉住的页脚条，所以它自己拿走三件套再装容器；
        其余页仍走 `_page` 那一条原路。容器本身来自 `settings_rows.settings_scroll`：四页
        （模型 / 对话偏好 / 记忆 / 高级）共用同一种滚动容器与同一对策略常量。
        """
        scroll = settings_scroll(
            self.tabs, name=f"ai-settings-page-{namespace.split('.')[-1]}")
        body = QWidget(scroll)
        form = column(body)
        form.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        scroll.setWidget(body)
        return scroll, body, form

    def _page(self, namespace: str) -> tuple[QWidget, QVBoxLayout]:
        scroll, body, form = self._scroll_page(namespace)
        self.tabs.addTab(scroll, dict(PAGE_TITLES)[namespace])
        return body, form

    def _draft(self, namespace: str) -> Draft:
        # 读盘一律走后端 `reload()`；这里只返回本地草稿（读盘未回来时是一份空占位，
        # 绝不因为取草稿就在 GUI 线程发 config.get）。
        if namespace not in self._drafts:
            self._drafts[namespace] = Draft.blank(namespace)
        return self._drafts[namespace]

    # ---------------------------------------------- 后台任务统一结局落点
    def _dispatch(self, kind: str, work, *, meta: tuple = ()) -> int:
        self._job_seq += 1
        job_id = self._job_seq
        ticket = (job_id, kind, tuple(meta))
        self._inflight_jobs.add(job_id)
        port = self._port_host.port()
        if port is None:
            log.info("AI 设置后台任务（%s）没有投递口，结局会被丢弃", kind)
        threading.Thread(
            target=_run_settings_job,
            args=(work, ticket, port, f"AI 设置 {kind}"),
            name="assistant-ai-settings",
            daemon=True,
        ).start()
        return job_id

    def is_busy(self) -> bool:
        """还有设置读/写/探测在后台没落地（页面 pending 或等待收口）。"""
        return bool(self._inflight_jobs or self._probe_thread is not None
                    or self._writer.is_busy() or self._workspace_writing)

    def wait_for_idle(self, timeout: float = 40.0) -> bool:
        """推进事件循环直到后台读/写收口（测试与收尾用）。"""
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        deadline = time.monotonic() + max(0.0, float(timeout))
        while time.monotonic() < deadline:
            if app is not None:
                app.processEvents()
            if not self.is_busy():
                if app is not None:
                    app.processEvents()
                if not self.is_busy():
                    return True
            time.sleep(0.005)
        if app is not None:
            app.processEvents()
        return not self.is_busy()

    def _set_model_status(self, text: str, tone: str = "", *, conn_id: str | None = "") -> None:
        """写模型页状态行；`conn_id` 指明连接归属，默认空串 = 全局/非连接级提示（切浏览不清）。"""
        self.status.setText(text, tone=tone)
        if not text or not conn_id:
            self._status_conn_id = ""
        else:
            self._status_conn_id = str(conn_id)

    def _set_pending_status(self, text: str, *, conn_id: str = "") -> None:
        self._pending_status_text = text
        self._set_model_status(text, tone="", conn_id=conn_id)

    def _clear_settled_pending_for_ticket(self, ticket, source_cid: str) -> None:
        """只精确清掉**本 ticket 写下且仍挂在来源连接名下**的那句在途提示。

        若用户已切到 B 并另有 B 自己的提示或 B 自己的另一笔「正在保存…」（归属为 B），
        `_status_conn_id` 与本 `source_cid` 不符且非空，绝不误清；只清理共享变量簿记。
        """
        own_text = self._pending_save_text_by_ticket.pop(ticket, None)
        if not own_text:
            return
        if self.status.text() == own_text and self._status_conn_id in (source_cid, ""):
            self._set_model_status("", "", conn_id="")
        if self._pending_status_text == own_text and not self._pending_save_text_by_ticket:
            self._pending_status_text = ""

    def _clear_pending_status(self, expected: str = "") -> None:
        if not self._pending_status_text:
            return
        if expected and self._pending_status_text != expected:
            return
        if self.status.text() == self._pending_status_text:
            self._set_model_status("")
        self._pending_status_text = ""

    @Slot(object)
    def _on_job_posted(self, payload) -> None:
        try:
            ticket, result, error = payload
            job_id, kind, meta = ticket
        except Exception:  # noqa: BLE001 - 不认识的载荷丢掉并记录
            log.warning("AI 设置收到不认识的后台结局：%r", payload)
            return
        self._inflight_jobs.discard(job_id)
        if kind == "reload":
            self._on_reload_done(meta, result, error)
        elif kind == "workspace":
            self._on_workspace_done(meta, result, error)
        elif kind == "execution_load":
            self._on_execution_load_done(meta, result, error)
        else:
            log.warning("AI 设置收到未知后台任务结局：%r", kind)

    def _note_local_edit(self) -> None:
        self._local_edit_seq += 1
        self._edit_generation += 1

    def _clear_deferred_write(self) -> None:
        self._deferred_write = False
        self._deferred_reason = ""
        self._deferred_force = False

    def _sync_pending_write(self, reason: str | None = None, force: bool | None = None) -> None:
        """把加载期的本地编辑快照交给存活写者：关窗后由它接管读盘、合并与落盘。"""
        if not (self._load_pending or self._reload_local_pending):
            return
        self._writer.register_pending(
            self,
            self._local_write_state(),
            client=self._client,
            config=self._config,
            reason=self._deferred_reason if reason is None else reason,
            previous_model=self._in_use_model_id(),
            force=bool(self._deferred_force if force is None else force),
        )

    def _hold_connection_for_close(self, host) -> None:
        """宿主关窗时，若还有模型写/加载期提交，把真实 lane 连接交给控制器持有到收口。"""
        if not self._writer.has_outstanding():
            return
        lane = getattr(host, "_harness_lane", None)
        if lane is None:
            return
        from .settings_connection_lease import detach_lane_connection

        held = detach_lane_connection(lane)
        if held is not None:
            self._writer.retain_connection(held)

    def _form_snapshot(self) -> dict[str, Any]:
        return {
            "base_url": self.base_url_edit.text(),
            "provider": self.provider_combo.currentData(),
            "protocol": self.protocol_combo.currentData(),
            "auth": self.auth_combo.currentData(),
            "label": self.label_edit.text() if hasattr(self, "label_edit") else "",
        }

    def _has_pending_local_edits(self) -> bool:
        if self._local_edit_seq != self._reload_started_edit_seq:
            return True
        if self.api_key_edit.text() != self._reload_started_key_text:
            return True
        if self._form_snapshot() != self._reload_started_form:
            return True
        current_draft = (self._drafts.get(PAGE_MODELS).document
                         if PAGE_MODELS in self._drafts else {})
        return current_draft != self._reload_started_draft

    def _kept_key_text(self) -> str:
        current = self.api_key_edit.text()
        return current if current != self._reload_started_key_text else ""

    @staticmethod
    def _connection_exists(document: Mapping[str, Any] | None, connection_id: str) -> bool:
        if not connection_id:
            return False
        return any(str(row.get("connectionId") or "") == connection_id
                   for row in (document or {}).get("connections") or [])

    def _local_write_state(self) -> dict[str, Any]:
        """把当前表单/草稿/密钥引用捕成一份纯数据快照（重读合并与关窗接管共用）。"""
        document = copy.deepcopy(self._capture_current_connection())
        return {
            "loaded": bool(self._reload_started_loaded),
            "base_document": copy.deepcopy(self._reload_started_persisted),
            "base_form": copy.deepcopy(self._reload_started_form),
            "base_credential_ref": self._reload_started_credential_ref,
            "local_document": document,
            "form": self._form_snapshot(),
            "credential_ref": self._credential_ref,
            "selected_protocol": self._selected_protocol(),
            "selected_auth_mode": self._selected_auth_mode(),
            "connection_id": self._connection_id,
            "added_connections": sorted(self._local_added_connections),
        }

    def _merge_initial_local(self, loaded_doc: dict[str, Any]) -> dict[str, Any]:
        """首屏读盘未回来时做的本地改动：按连接 ID 保留新增连接，只改占位表单时落到读回默认连接。"""
        merged = merge_initial_local_document(loaded_doc, self._local_write_state())
        self._drafts.setdefault(PAGE_MODELS, Draft.blank(PAGE_MODELS)).document = merged
        return merged

    def _merged_local_document(self, loaded_doc: dict[str, Any]) -> dict[str, Any]:
        state = self._local_write_state()
        if state["loaded"]:
            merged = merge_loaded_local_document(loaded_doc, state)
            self._drafts.setdefault(PAGE_MODELS, Draft.blank(PAGE_MODELS)).document = merged
            return merged
        return self._merge_initial_local(loaded_doc)

    def _dispatch_reload(self, generation: int) -> None:
        self._probe_pending_context = None
        client = self._client

        def work():
            loaded: dict[str, Draft] = {}
            failures: dict[str, BaseException] = {}
            for namespace in (PAGE_MODELS, PAGE_EXECUTION):
                try:
                    loaded[namespace] = client.load(namespace)
                except Exception as exc:  # noqa: BLE001 - 面板不能因为读失败就打不开
                    failures[namespace] = _bare_failure(exc)
            return loaded, failures

        self._dispatch("reload", work, meta=(generation,))

    def reload(self) -> None:
        """把两份文档读成控件。读不到就说读不到，不画一份空白当默认。

        读盘在后台线程（`config.get` 默认 125 s 超时）：本方法只排队并显示 pending，
        打开设置/重读都不阻塞 GUI；并发重读按 `_load_generation` 只收最后一次回执。
        有模型写盘在排队时先等控制器收口再读，避免读到一次会被随后回执改写的旧文档。
        """
        if self._pending_status_text != _LOADING_TEXT:
            self._status_before_load = (
                self.status.text(), str(self.status.property("tone") or ""))
        self._clear_probe_retry()
        self._load_generation += 1
        generation = self._load_generation
        self._draft_epoch += 1
        self._edit_generation += 1
        self._probe_binding = None
        if not self._reload_local_pending:
            self._reload_started_loaded = bool(self._page_loaded)
            self._reload_started_edit_seq = self._local_edit_seq
            self._reload_started_draft = copy.deepcopy(
                self._drafts[PAGE_MODELS].document) if PAGE_MODELS in self._drafts else {}
            self._reload_started_persisted = copy.deepcopy(self._persisted.get(PAGE_MODELS) or {})
            self._reload_started_form = self._form_snapshot()
            self._reload_started_key_text = self.api_key_edit.text()
            self._reload_started_credential_ref = self._credential_ref
            self._deferred_write = False
            self._deferred_reason = ""
            self._deferred_force = False
        self._load_pending = True
        self._page_loaded = False
        self._set_pending_status(_LOADING_TEXT)
        if self._writer.is_busy():
            self._reload_waiting_writer = True
            return
        self._reload_waiting_writer = False
        self._dispatch_reload(generation)

    def _on_reload_done(self, meta: tuple, result, error) -> None:
        generation = int(meta[0]) if meta else 0
        if generation != self._load_generation:
            log.info("设置重读回执已过期（代次 %s != %s），丢弃", generation, self._load_generation)
            return
        if self._writer.is_busy():
            self._reload_waiting_writer = True
            return
        self._load_pending = False
        self._page_loaded = True
        self._reload_waiting_writer = False
        failed: list[str] = []
        if error is not None:
            loaded, failures = {}, {namespace: error for namespace in (PAGE_MODELS, PAGE_EXECUTION)}
        elif result is None:
            failure = RuntimeError("后台读取设置没有返回结果")
            loaded, failures = {}, {namespace: failure for namespace in (PAGE_MODELS, PAGE_EXECUTION)}
        else:
            loaded, failures = result
        if PAGE_EXECUTION in failures:
            exc = failures[PAGE_EXECUTION]
            log.warning("读取 %s 失败：%s", PAGE_EXECUTION, human_error.detail(exc))
            self._set_model_status(human_error.for_config(exc, hint="切到别的页再回来会重读"))
            self._drafts[PAGE_EXECUTION] = Draft.blank(PAGE_EXECUTION)
            failed.append(PAGE_EXECUTION)
        else:
            exec_draft = loaded.get(PAGE_EXECUTION)
            if isinstance(exec_draft, Draft):
                self._drafts[PAGE_EXECUTION] = exec_draft
                self._persisted[PAGE_EXECUTION] = dict(exec_draft.document)
            else:
                self._drafts[PAGE_EXECUTION] = Draft.blank(PAGE_EXECUTION)
        local_edits = self._has_pending_local_edits() or self._reload_local_pending
        deferred_write = self._deferred_write
        deferred_reason = self._deferred_reason
        deferred_force = self._deferred_force
        model_merge_pending = False
        preferred_connection = None
        keep_key_text = ""
        skip_model_render = False
        if PAGE_MODELS in failures:
            exc = failures[PAGE_MODELS]
            log.warning("读取 %s 失败：%s", PAGE_MODELS, human_error.detail(exc))
            self._set_model_status(human_error.for_config(
                exc, hint="切到别的页再回来会重读"))
            if local_edits:
                self._drafts.setdefault(PAGE_MODELS, Draft.blank(PAGE_MODELS))
                skip_model_render = True
                self._reload_local_pending = True
                if self._deferred_write or deferred_write:
                    self._deferred_write = True
                    self._deferred_reason = deferred_reason
                    self._deferred_force = bool(deferred_force or self._deferred_force)
                self._sync_pending_write()
            else:
                self._drafts[PAGE_MODELS] = Draft.blank(PAGE_MODELS)
                self._reload_local_pending = False
                self._clear_deferred_write()
                self._writer.clear_pending(self)
            failed.append(PAGE_MODELS)
        else:
            self._clear_deferred_write()
            self._reload_local_pending = False
            model_draft = loaded.get(PAGE_MODELS)
            if not isinstance(model_draft, Draft):
                self._drafts[PAGE_MODELS] = Draft.blank(PAGE_MODELS)
                self._writer.clear_pending(self)
            else:
                loaded_doc = dict(model_draft.document)
                loaded_revision = int(model_draft.revision)
                if local_edits:
                    merged = self._merged_local_document(loaded_doc)
                    self._drafts[PAGE_MODELS] = Draft(
                        namespace=PAGE_MODELS, document=merged, revision=loaded_revision)
                    self._persisted[PAGE_MODELS] = loaded_doc
                    self._writer.set_baseline(loaded_doc, loaded_revision)
                    keep_key_text = self._kept_key_text()
                    if self._connection_exists(merged, self._connection_id):
                        preferred_connection = self._connection_id
                    self._local_added_connections.clear()
                    model_merge_pending = True
                else:
                    self._drafts[PAGE_MODELS] = model_draft
                    self._persisted[PAGE_MODELS] = loaded_doc
                    self._writer.set_baseline(loaded_doc, loaded_revision)
                self._writer.clear_pending(self)
        self._models_unreadable = PAGE_MODELS in failed
        if failed:
            self._pending_status_text = ""
        elif self._status_before_load[0] and self._status_before_load[0] not in (
                _LOADING_TEXT, _SAVING_TEXT):
            # 读成功时沿用重读之前那句结果（旧行为：reload 只报读失败，不动已有回执）。
            previous_text, previous_tone = self._status_before_load
            self._pending_status_text = ""
            self._set_model_status(previous_text, tone=previous_tone)
        else:
            self._clear_pending_status(_LOADING_TEXT)
        if not skip_model_render:
            self._render_models(preferred_connection_id=preferred_connection)
        if keep_key_text:
            self.api_key_edit.setText(keep_key_text)
            self._sync_unsaved()
        self._render_execution()
        if model_merge_pending:
            merged = self._drafts[PAGE_MODELS].document
            if deferred_write or merged != self._persisted.get(PAGE_MODELS):
                self._persist_document(deferred_reason, force=deferred_force)
        if self._workspace_queued is not None and not self._workspace_writing:
            self._start_next_workspace_write()
        self._maybe_auto_discover_after_load()

    def _on_writer_idle(self) -> None:
        if self._load_pending and self._reload_waiting_writer:
            self._reload_waiting_writer = False
            self._set_pending_status(_LOADING_TEXT)
            self._dispatch_reload(self._load_generation)

    def _maybe_auto_discover_after_load(self) -> None:
        if not self._auto_discover_after_load:
            return
        self._auto_discover_after_load = False
        if self._auto_discover_done or not self.isVisible():
            return
        self._auto_discover_done = True
        self._schedule_auto_discover()

    def _schedule_auto_discover(self) -> None:
        if self._probe is None:
            return
        if self._models_unreadable or not self._current_connection():
            # 文档都没读到：连"这一条连接是谁、地址在哪"都不知道，发一次请求只会得到
            # 一句"这个地址不像网址"，把状态行里那句真原因（读不到设置）顶掉。
            return
        QTimer.singleShot(0, self._on_fetch_models)
    # ------------------------------------------------------------ 模型与连接
    def _build_models_page(self) -> None:
        """「模型」页主从任务流：供应商列表 → 供应商详情 → 模型高级配置。

        - 顶部钉住详情头（供应商名、接口格式、Base URL、密钥状态、「测试连接」）与状态反馈条，
          切换供应商时详情滚回顶部；底部钉住密钥/重试/冲突动作条，均不随滚动区移动。
        - 滚动区只有一层（`model_scroll`），内部左侧是供应商列表，右侧依次是当前默认模型、
          模型列表、当前模型能力与上下文、连接与密钥；所有写盘仍走 `_persist_document`。
        - 密钥只在「保存密钥」点击时写系统凭据；按钮只在密钥框有内容时出现。
        """
        models_tab = provider_flow.ModelFlowTab(self.tabs)
        models_tab.setObjectName("ai-settings-tab-models")
        models_tab._flow_config = self._config
        shell = column(models_tab, spacing=0, margins=(0, 0, 0, 0))
        shell.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)

        self.model_page = ModelFlowPage((), footer=None)


        # ---- 服务商预设与连接字段 ----
        self.connection_combo = SettingsCombo(models_tab)
        self.connection_combo.setObjectName("ai-settings-connection")
        self.connection_combo.setAccessibleName(settings_copy.MODEL_CONNECTION_TITLE)
        _readable_combo(self.connection_combo)
        self.connection_combo.activated.connect(self._on_connection_selected)
        self.connection_combo.setVisible(False)

        self.add_connection_button = QPushButton(settings_copy.MODEL_CONNECTION_ACTION, models_tab)
        self.add_connection_button.setObjectName("ai-settings-add-connection")
        self.add_connection_button.setAutoDefault(False)
        self.add_connection_button.setToolTip("新增一家服务商；选择预设即可自动填好地址与接口格式")
        self.add_connection_button.clicked.connect(self._on_add_connection)

        self.provider_combo = SettingsCombo(models_tab)
        self.provider_combo.setMinimumWidth(96)
        self.provider_combo.setObjectName("ai-settings-provider")
        for name, protocol, url in PROVIDER_PRESETS:
            self.provider_combo.addItem(name, (protocol, url))
        provider_row = SettingsRow(settings_copy.MODEL_PROVIDER_TITLE,
                                   settings_copy.MODEL_PROVIDER_DESC,
                                   control=_readable_combo(self.provider_combo))
        self.provider_row = provider_row

        self.label_edit = SettingsLineEdit(models_tab)
        self.label_edit.setObjectName("ai-settings-connection-label")
        self.label_edit.setPlaceholderText("留空按服务商或接口地址显示")
        self.label_edit.setAccessibleName(CONNECTION_LABEL_TITLE)
        label_row = SettingsRow(CONNECTION_LABEL_TITLE, "同一家的多个连接用名字分开",
                                control=_stacked(self.label_edit))
        self.label_row = label_row

        self.base_url_edit = SettingsLineEdit(models_tab)
        self.base_url_edit.setObjectName("ai-settings-baseurl")
        self.base_url_edit.setPlaceholderText("https://…/v1")
        base_url_row = SettingsRow(settings_copy.MODEL_BASE_URL_TITLE,
                                   settings_copy.MODEL_BASE_URL_DESC,
                                   control=_stacked(self.base_url_edit))
        self.base_url_row = base_url_row

        self.protocol_combo = SettingsCombo(models_tab)
        self.protocol_combo.setMinimumWidth(96)
        self.protocol_combo.setObjectName("ai-settings-protocol")
        for protocol, label in PROTOCOL_ITEMS:
            self.protocol_combo.addItem(label, protocol)
        self._protocol_row = SettingsRow(settings_copy.MODEL_PROTOCOL_TITLE,
                                         settings_copy.MODEL_PROTOCOL_DESC,
                                         control=_readable_combo(self.protocol_combo))

        self.auth_combo = SettingsCombo(models_tab)
        self.auth_combo.setMinimumWidth(96)
        self.auth_combo.setObjectName("ai-settings-auth-mode")
        for mode, label in AUTH_MODE_CHOICES:
            self.auth_combo.addItem(label, mode)
        self._auth_row = SettingsRow(settings_copy.MODEL_AUTH_TITLE,
                                     settings_copy.MODEL_AUTH_DESC,
                                     control=_readable_combo(self.auth_combo))

        # ---- 密钥与验证 ----
        self.api_key_edit = SettingsLineEdit(models_tab)
        self.api_key_edit.setObjectName("ai-settings-api-key")
        self.api_key_edit.setEchoMode(SettingsLineEdit.EchoMode.Password)
        self.api_key_edit.setPlaceholderText(settings_copy.MODEL_KEY_PLACEHOLDER)
        self.api_key_edit.setAccessibleDescription(
            f"{settings_copy.MODEL_KEY_DESC} {_KEY_FIELD_ESC_HINT}")
        self.api_key_edit.setToolTip(_KEY_FIELD_ESC_HINT)
        self.api_key_edit.installEventFilter(self)
        key_control = QWidget(models_tab)
        self._key_layout = QHBoxLayout(key_control)
        self._key_layout.setContentsMargins(0, 0, 0, 0)
        self._key_layout.setSpacing(theme.SPACE_12)
        self.key_status = QLabel(settings_copy.MODEL_KEY_MISSING, key_control)
        self.key_status.setMinimumWidth(0)
        self.key_status.setObjectName("ai-settings-key-status")
        self.api_key_edit.setMinimumWidth(120)
        self.api_key_edit.setMaximumWidth(260)
        self.api_key_edit.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._key_layout.addWidget(self.api_key_edit, 10, Qt.AlignmentFlag.AlignVCenter)
        self._key_layout.addWidget(self.key_status, 0, Qt.AlignmentFlag.AlignVCenter)
        self._key_layout.addStretch(1)
        key_row = SettingsRow(settings_copy.MODEL_KEY_TITLE, settings_copy.MODEL_KEY_DESC,
                              control=_stacked(key_control))
        self.key_row = key_row
        self._credential_ref = ""

        self.inference_probe_check = SettingsCheck("", models_tab)
        self.inference_probe_check.setObjectName("ai-settings-inference-probe")
        self.inference_probe_check.setChecked(True)
        self.inference_probe_check.setAccessibleName(settings_copy.MODEL_VERIFY_TITLE)
        verify_row = SettingsRow(settings_copy.MODEL_VERIFY_TITLE,
                                 settings_copy.MODEL_VERIFY_DESC,
                                 control=self.inference_probe_check)
        self.verify_row = verify_row
        self.test_button = QPushButton(settings_copy.MODEL_TEST_ACTION, models_tab)
        self.test_button.setObjectName("ai-settings-test")
        self.test_button.setAutoDefault(False)
        self.test_button.setToolTip("测试当前连接；是否发一次真实提问由「真实请求验证」开关决定")
        self.test_button.setAccessibleDescription("测试连接。失败会在详情上方给出重试入口")
        self.test_button.clicked.connect(self._on_test_connection)

        # ---- 模型列表与模型高级配置 ----
        self.model_list = model_list.ModelList(models_tab)
        self.model_list.default_requested.connect(self._on_default_requested)
        self.model_list.edit_requested.connect(self._on_edit_model_requested)
        self.model_list.delete_confirmed.connect(self._on_delete_confirmed)
        self.model_list.delete_cancelled.connect(self._on_delete_cancelled)
        self.model_list.add_requested.connect(self._on_model_added)
        self.model_list.fetch_requested.connect(self._on_fetch_models)
        self.model_list.key_button.clicked.connect(self._focus_key)
        self.model_overview = model_overview.CurrentModelSummary(
            self.model_list.active_title, self.model_list.active_label, models_tab)
        self.model_overview.switch_button.clicked.connect(self._show_switch_model_menu)
        self.model_overview.layout().setContentsMargins(0, 0, 0, 6)
        self.model_overview.layout().setSpacing(2)
        ov_row_layout = self.model_overview.layout().itemAt(1).layout()
        avatar = QLabel(models_tab)
        avatar.setObjectName("ai-settings-model-brand-avatar")
        avatar.setFixedSize(28, 28)
        avatar.setAccessibleName("肥鱼助手")
        avatar.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        avatar.setPixmap(_brand_avatar_pixmap(28))
        self.model_brand_avatar = avatar
        ov_row_layout.setAlignment(self.model_overview.switch_button, Qt.AlignmentFlag.AlignRight)
        self.model_overview.switch_button.setMaximumWidth(140)
        self.model_overview.switch_button.setText("切换模型")
        self.model_overview.switch_button.setToolTip("切换全局默认模型（下一轮提问生效）")

        models_row = SettingsRow(settings_copy.MODEL_MODELS_TITLE,
                                 settings_copy.MODEL_MODELS_DESC,
                                 control=self.model_list)
        models_row.line.setVisible(False)
        models_row.root.setContentsMargins(0, 0, 0, 0)
        self._models_group = SettingsGroup(settings_copy.MODEL_GROUP_MODELS, (models_row,))
        self.models_count_label = QLabel("", self._models_group.header)
        self.models_count_label.setObjectName("providerModelsCount")
        self._models_group.header.layout().addWidget(self.models_count_label, 0)

        self.model_facts = ModelFactsEditor(
            models_tab, self_disclosure=False, config=self._config)
        self.model_facts.edited.connect(self._on_facts_edited)
        self.model_facts.setProperty("compactHints", True)
        self._polish_facts_fields()
        facts_control = QWidget(models_tab)
        facts_layout = column(facts_control, spacing=theme.SPACE_8)
        self.facts_source_label = QLabel("", facts_control)
        self.facts_source_label.setObjectName("settings-row-desc")
        self.facts_source_label.setWordWrap(True)
        self.facts_target_label = QLabel("", facts_control)
        self.facts_target_label.setObjectName("ai-settings-facts-target")
        facts_layout.addWidget(self.facts_source_label)
        facts_layout.addWidget(self.model_facts)
        self._facts_row = SettingsRow(settings_copy.MODEL_FACTS_TITLE, "",
                                      control=_stacked(facts_control))
        self._facts_row.line.setVisible(False)
        self._facts_row.root.setContentsMargins(0, 0, 0, 0)
        self._caps_group = SettingsGroup(CAPABILITIES_GROUP_TITLE, (self._facts_row,))
        self.facts_target_label.setWordWrap(True)
        self.facts_target_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        facts_layout.insertWidget(0, self.facts_target_label)
        self.capabilities_group = self._caps_group

        self._connection_group = SettingsGroup(
            CONNECTION_KEYS_GROUP_TITLE,
            (label_row, provider_row, base_url_row, self._protocol_row,
             self._auth_row, key_row, verify_row))
        self._connection_rows = tuple(self._connection_group.rows)
        self._connection_separators = list(self._connection_group.separators)
        self._details_auto_opened = False

        # ---- 右栏滚动内容：紧凑当前模型条 + 三个详情组 ----
        detail_col = QWidget(self.model_page.column_widget)
        detail_col.setObjectName("modelDetailColumn")
        detail_col.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        detail_lay = column(detail_col, spacing=theme.SETTINGS_GROUP_GAP)

        hero = QWidget(detail_col)
        hero.setObjectName("ai-settings-model-hero")
        hero_layout = QHBoxLayout(hero)
        hero_layout.setContentsMargins(0, 0, 0, 0)
        hero_layout.setSpacing(10)
        hero_layout.addWidget(avatar, 0, Qt.AlignmentFlag.AlignVCenter)
        hero_layout.addWidget(self.model_overview, 1)
        detail_lay.addWidget(hero)
        detail_lay.addWidget(self._models_group)
        detail_lay.addWidget(self._caps_group)
        detail_lay.addWidget(self._connection_group)
        detail_lay.addStretch(1)
        self.model_flow = detail_col

        # ---- 左栏供应商列表 ----
        self.provider_rail = provider_flow.ProviderRail(self.add_connection_button, self.model_page.column_widget)
        self.provider_rail.chosen.connect(self._select_provider_from_list)

        model_split_host = QWidget(self.model_page.column_widget)
        model_split_host.setObjectName("modelProviderWorkspace")
        model_split_host.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        split_lay = QHBoxLayout(model_split_host)
        split_lay.setContentsMargins(0, 0, 0, 0)
        split_lay.setSpacing(provider_flow.SPLIT_GAP)
        split_lay.addWidget(self.provider_rail, 0, Qt.AlignmentFlag.AlignTop)
        split_lay.addWidget(detail_col, 1, Qt.AlignmentFlag.AlignTop)
        self.model_split_host = model_split_host
        model_split_host.installEventFilter(self)
        self._overview = models_tab
        self.model_page.column.insertWidget(0, model_split_host, 1)
        self.model_page.groups = (self._models_group, self._caps_group,
                                  self._connection_group)
        self.model_page.add_resize_listener(self._sync_model_rows_min_height)

        # ---- 详情头内容（钉在滚动区外上方）----
        header_content = QWidget(models_tab)
        header_content.setObjectName("providerDetailHeader")
        self.detail_header_content = header_content
        dh_lay = QVBoxLayout(header_content)
        dh_lay.setContentsMargins(0, 0, 0, 8)
        dh_lay.setSpacing(4)
        self.provider_detail_title = SafeElideLabel("", header_content)
        self.provider_detail_title.setObjectName("providerDetailTitle")
        self.provider_detail_title.setMinimumWidth(40)
        self.provider_protocol_badge = QLabel("", header_content)
        self.provider_protocol_badge.setObjectName("providerProtocolBadge")
        dh_right = QHBoxLayout()
        dh_right.setContentsMargins(0, 0, 0, 0)
        dh_right.setSpacing(8)
        self.provider_key_badge = QLabel("", header_content)
        self.provider_key_badge.setObjectName("providerKeyBadge")
        self.provider_key_badge.setProperty("tone", "muted")
        dh_right.addWidget(self.provider_key_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        self.test_button.setMinimumHeight(30)
        dh_right.addWidget(self.test_button, 0, Qt.AlignmentFlag.AlignVCenter)
        row_one = QHBoxLayout()
        row_one.setContentsMargins(0, 0, 0, 0)
        row_one.setSpacing(12)
        row_one.addWidget(self.provider_detail_title, 1)
        dh_right.insertWidget(0, self.provider_protocol_badge, 0)
        row_one.addLayout(dh_right, 0)
        dh_lay.addLayout(row_one)
        self.provider_baseurl_label = SafeElideLabel("", header_content)
        self.provider_baseurl_label.setObjectName("providerBaseUrlLabel")
        dh_lay.addWidget(self.provider_baseurl_label, 0)

        self.model_scroll = settings_scroll(models_tab, name="ai-settings-page-connections")
        self.model_scroll.setWidget(self.model_page)
        self.model_scroll.viewport().installEventFilter(self)
        self.model_page_scroll = self.model_page

        # ---- 底部动作 footer ----
        footer = QWidget(models_tab)
        footer.setObjectName("ai-settings-model-footer")
        foot = column(footer, spacing=8)
        self.unsaved_mark = QLabel("", footer)
        self.unsaved_mark.setObjectName("ai-settings-unsaved")
        self.unsaved_mark.setWordWrap(True)
        self.unsaved_mark.hide()
        self.save_key_button = QPushButton(settings_copy.MODEL_KEY_SAVE, footer)
        self.save_key_button.setObjectName("ai-settings-save-key")
        self.save_key_button.setAutoDefault(False)
        self.save_key_button.clicked.connect(lambda: self._on_save(PAGE_MODELS))
        self.save_key_button.hide()
        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(8)
        buttons.addStretch(1)
        buttons.addWidget(self.save_key_button)
        foot.addWidget(self.unsaved_mark)
        foot.addLayout(buttons)

        self.detail_header = AxisPinnedBar(header_content, self.model_page, models_tab,
                                           bottom_pad=6, rule=True)
        self.detail_header.setObjectName("providerDetailPinnedHeader")
        self._probe_retry_purpose = ""
        self.retry_button = QPushButton(_PROBE_RETRY_FETCH, models_tab)
        self.retry_button.setObjectName("ai-settings-retry-probe")
        self.retry_button.setAutoDefault(False)
        self.retry_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.retry_button.clicked.connect(self._on_retry_probe)
        self.retry_button.hide()
        self.rebase_button = QPushButton(settings_copy.MODEL_SAVE_REBASE, models_tab)
        self.rebase_button.setObjectName("ai-settings-save-rebase")
        self.rebase_button.setAutoDefault(False)
        self.rebase_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.rebase_button.setToolTip("用你这边的改动覆盖服务端当前版本，再写一次")
        self.rebase_button.clicked.connect(self._on_rebase_and_save)
        self.rebase_button.hide()

        status_holder = QWidget(models_tab)
        status_row_lay = QHBoxLayout(status_holder)
        status_row_lay.setContentsMargins(0, 0, 0, 0)
        status_row_lay.setSpacing(8)
        self.status = _SettingsStatus(status_holder)
        self.status.setObjectName("ai-settings-status")
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        # 显式固定槽位容器常驻 30px：status 自身隐藏时 isVisible() 仍是 False，但父布局槽位不塌。
        self.status.setMinimumHeight(30)
        self.status.hide()
        status_slot = QWidget(status_holder)
        status_slot.setObjectName("model-status-slot")
        status_slot.setMinimumHeight(30)
        status_slot.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        status_slot_lay = QHBoxLayout(status_slot)
        status_slot_lay.setContentsMargins(0, 0, 0, 0)
        status_slot_lay.setSpacing(0)
        status_slot_lay.addWidget(self.status, 1)
        status_row_lay.addWidget(status_slot, 1)
        status_row_lay.addWidget(self.retry_button, 0, Qt.AlignmentFlag.AlignTop)
        status_row_lay.addWidget(self.rebase_button, 0, Qt.AlignmentFlag.AlignTop)
        self.feedback_bar = AxisPinnedBar(status_holder, self.model_page, models_tab, bottom_pad=0)
        self.feedback_bar.setObjectName("modelFeedbackStrip")
        self.model_footer = AxisPinnedBar(footer, self.model_page, models_tab, bottom_pad=10, rule=True)
        self.model_footer.footer = footer
        self.model_footer.setObjectName("settings-pinned-footer")
        self._sync_model_footer_visibility()

        shell.addWidget(self.detail_header, 0)
        shell.addWidget(self.feedback_bar, 0)
        shell.addWidget(self.model_scroll, 1)
        shell.addWidget(self.model_footer, 0)
        models_tab.refresh_theme()
        self.tabs.addTab(models_tab, dict(PAGE_TITLES)[PAGE_MODELS])

        # ---- 即时生效接线 ----
        self.provider_combo.currentIndexChanged.connect(self._select_provider)
        self.provider_combo.activated.connect(lambda _index: self._persist_document())
        self.protocol_combo.currentIndexChanged.connect(self._sync_auth_choices)
        self.protocol_combo.activated.connect(self._on_protocol_picked)
        self.auth_combo.activated.connect(lambda _index: self._persist_document())
        self.base_url_edit.editingFinished.connect(self._persist_document)
        self.label_edit.editingFinished.connect(self._on_label_commit)
        self.label_edit.textChanged.connect(lambda _text: self._sync_detail_header())
        self.api_key_edit.textChanged.connect(lambda _text: self._sync_unsaved())
        self.api_key_edit.textChanged.connect(lambda _text: self._sync_key_status())
        if self.model_facts.window_edit is not None:
            self.model_facts.window_edit.editingFinished.connect(self._on_facts_commit)
        self.model_facts.commit_requested.connect(self._on_facts_commit)
        self._sync_protocol_row()

    def _on_protocol_picked(self, _index: int = 0) -> None:
        self._sync_detail_header()
        self._persist_document()

    def _on_label_commit(self) -> None:
        self._sync_provider_rail()
        self._sync_detail_header()
        self._persist_document()

    def _select_provider_from_list(self, connection_id: str) -> None:
        """左栏点选/方向键选供应商：只切正在查看与编辑的详情，不改默认模型、不写 CAS。"""
        cid = str(connection_id or "")
        index = self.connection_combo.findData(cid)
        if index < 0:
            self._sync_provider_rail()
            return
        if cid == self._connection_id:
            self.provider_rail.select_only(cid)
            return
        if self.api_key_edit.text().strip():
            self.provider_rail.select_only(self._connection_id)
            self._set_model_status(settings_copy.MODEL_KEY_FIRST_SWITCH, tone="warn")
            if not self.save_key_button.isHidden():
                self.save_key_button.setFocus(Qt.FocusReason.OtherFocusReason)
            return
        with height_batch():
            self._capture_current_connection()
            self._load_connection(cid)
            self.connection_combo.setCurrentIndex(max(0, self.connection_combo.findData(cid)))
            self.provider_rail.select_only(cid)
        self.provider_rail.focus_connection(cid)
        self._clear_probe_retry()

    def _sync_provider_rail(self) -> None:
        if not hasattr(self, "provider_rail"):
            return
        document = self._draft(PAGE_MODELS).document
        connections = [dict(row) for row in (document.get("connections") or [])]
        default_conn_id = str((document.get("assistantModelRef") or {}).get("connectionId") or "")
        pending_conn = self._connection_id if self.api_key_edit.text().strip() else ""
        self.provider_rail.sync_rows(
            connections, selected_id=self._connection_id,
            default_conn_id=default_conn_id, pending_key_conn=pending_conn)
        self.connection_combo.blockSignals(True)
        try:
            self.connection_combo.clear()
            for row in connections:
                cid = str(row.get("connectionId") or "")
                title = self._connection_title(row)
                self.connection_combo.addItem(title, cid)
                address = str(row.get("baseUrl") or "").strip()
                self.connection_combo.setItemData(
                    self.connection_combo.count() - 1,
                    title + (chr(10) + address if address else ""),
                    Qt.ItemDataRole.ToolTipRole)
            target = self.connection_combo.findData(self._connection_id)
            self.connection_combo.setCurrentIndex(max(0, target) if self.connection_combo.count() else -1)
        finally:
            self.connection_combo.blockSignals(False)

    def _sync_detail_header(self) -> None:
        if not hasattr(self, "provider_detail_title"):
            return
        current = self._current_connection()
        title = provider_flow.provider_short_name(current) if current else "供应商"
        self.provider_detail_title.setText(title)
        self.provider_protocol_badge.setText(provider_flow.protocol_label(self._selected_protocol()))
        self.provider_baseurl_label.setText(self.base_url_edit.text().strip() or "未填接口地址")
        key_text, key_tone = provider_flow.key_state_info(
            current, pending_key=bool(self.api_key_edit.text().strip()),
            credential_saved=bool(self._credential_ref.strip()))
        self.provider_key_badge.setText(key_text)
        if self.provider_key_badge.property("tone") != key_tone:
            self.provider_key_badge.setProperty("tone", key_tone)
            self.provider_key_badge.style().unpolish(self.provider_key_badge)
            self.provider_key_badge.style().polish(self.provider_key_badge)
        count = len(self._current_models())
        self.models_count_label.setText(f"{count} 个模型")

    def showEvent(self, event) -> None:  # noqa: N802 - Qt API
        """进页自动发现**一次**（规格 §3.2）：不阻塞、不重复、**不要求已有模型名**。

        改前的条件里带着"当前模型名非空"就返回，于是新建连接（模型表本来就空）永远不
        自动发现——那就是"还得自己填"的直接代码原因。现在唯一的前置是"有没有探测入口"
        （`_probe is None` 是自测面：没有探测端点，跳过即可，不抛、也不假发一次）。
        """
        super().showEvent(event)
        self._sync_model_density()
        if self._auto_discover_done:
            return
        if self._load_pending:
            # 读盘还没回来：等读到的文档落地再决定要不要自动发现（否则空占位会误判"没有连接"）。
            self._auto_discover_after_load = True
            return
        self._auto_discover_done = True
        self._schedule_auto_discover()

    # ---- 草稿 <-> 文档 ------------------------------------------------------
    def _document(self) -> dict:
        return self._draft(PAGE_MODELS).document

    def _current_connection(self, document: Mapping[str, Any] | None = None) -> dict:
        """文档里正在编辑的那一条连接（没有就是空字典）。"""
        for row in (document or self._document()).get("connections") or []:
            if row.get("connectionId") == self._connection_id:
                return dict(row)
        return {}

    def _current_models(self) -> list[dict]:
        """正在编辑的那条连接的 `models[]`（草稿里的那一份，复制一份出来）。"""
        return [dict(row) for row in (self._current_connection().get("models") or [])]

    def _provider_key(self) -> str:
        """当前这条连接在**已验证目录**里对应哪一家；认不出就是空串（不猜）。

        优先用服务商预设（用户刚选的），其次用接口地址的主机名（保存过的连接只剩
        protocol + baseUrl）。两个都认不出 = 私有端点：目录一个字都不填，让它走
        "一次性补全"，绝不按模型名去猜一个窗口。
        """
        name = self.provider_combo.currentText()
        preset = model_catalog.provider_for_preset(name)
        if preset:
            return preset
        return model_catalog.provider_for_base_url(self.base_url_edit.text().strip())

    def _catalog_facts(self, models=None) -> dict:
        """→ ``{模型 id: 目录给的 facts}``（认不出这一家就空表）。"""
        provider = self._provider_key()
        if not provider:
            return {}
        rows = self._current_models() if models is None else list(models or [])
        return {str(row.get("id") or ""): model_catalog.facts_for(provider, row.get("id"))
                for row in rows if str(row.get("id") or "")}

    def _resolved_models(self, models=None) -> list:
        """草稿里的模型行 + **目录**补的空缺（只为显示/保存用，不改草稿对象本身）。"""
        rows = [dict(row) for row in (
            self._current_models() if models is None else list(models or []))]
        merged, _filled = model_caps.merge_rows(rows, catalog=self._catalog_facts(rows))
        return merged

    def _store_models(self, models) -> None:
        """把 `models[]` 写回草稿**这一条连接**；其它连接一个字节都不碰。"""
        draft = self._draft(PAGE_MODELS)
        document = dict(draft.document)
        connections = [dict(row) for row in (document.get("connections") or [])]
        position = next((index for index, row in enumerate(connections)
                         if row.get("connectionId") == self._connection_id), -1)
        if position < 0:
            connections.append({
                "connectionId": self._connection_id,
                "protocol": self._selected_protocol(),
                "baseUrl": self.base_url_edit.text().strip(),
            })
            position = len(connections) - 1
        current = dict(connections[position])
        current["models"] = [dict(row) for row in models]
        connections[position] = current
        document["connections"] = connections
        draft.document = document

    def _in_use_model_id(self) -> str:
        """在用模型：`assistantModelRef` 的 `connectionId + modelId` **一起**命中才有。

        只比模型名是不行的——两条连接里都可能有 `gpt-x`，把另一条连接的同名模型标成
        「在用」，用户会以为顶栏显示的是它。
        """
        reference = self._document().get("assistantModelRef") or {}
        if str(reference.get("connectionId") or "") != self._connection_id:
            return ""
        return str(reference.get("modelId") or "")

    # ---- 列表 --------------------------------------------------------------
    def models(self) -> list[str]:
        """正在编辑的那条连接的模型 ID（顺序 = 列表里的顺序）。测试与面板共用。"""
        return [str(row.get("id") or "") for row in self._current_models()]

    def add_model(self, model_id: str) -> bool:
        """手填一个模型进草稿：`添加模型` 与测试共用的**唯一**入口。

        新模型的三项能力写成 `unknown/absent`——这是"用户没说过"的记录，不是猜：
        `model_caps.capability_payload` 遇到"有契约键但每一项都未声明"时一个
        `--capabilities` 都不传，所以老用户不会因为"加了个模型"忽然发不出图片。
        """
        name = str(model_id or "").strip()
        if not name or name in self.models():
            return False
        models = self._current_models()
        models.append({"id": name, "facts": {
            key: {"state": "unknown", "source": model_caps.SOURCE_ABSENT}
            for key in model_caps.CONTRACT_KEYS
        }})
        models.sort(key=lambda row: str(row.get("id") or "").casefold())
        self._store_models(models)
        self._sync_model_list()
        return True

    def set_default_model(self, model_id: str) -> bool:
        """把某一行设为默认：写草稿里的 `assistantModelRef`，随后由调用方写盘。

        `_on_default_requested` 紧接着调 `_persist_document()`（这一页没有保存按钮，改动
        即写入）；这个函数自己只管草稿。这里**不**调 `mirror_provider`：那一步只在
        `config.patch` 回执 `committed` 之后（规格 §3.1 / §3.3），提前调就是把"还没写进
        文档的东西"当成生效了。
        """
        name = str(model_id or "").strip()
        if not name or name not in self.models():
            return False
        draft = self._draft(PAGE_MODELS)
        document = dict(draft.document)
        document["assistantModelRef"] = {
            "connectionId": self._connection_id,
            "modelId": name,
            "protocol": self._selected_protocol(),
        }
        draft.document = document
        self._sync_model_list()
        return True

    @property
    def edit_model_id(self) -> str:
        """能力编辑器当前对准的模型 ID（与在用默认模型分开；K32 验收直接读这个值）。"""
        return self._edit_target_id

    def _preferred_edit_model(self, models, in_use: str) -> str:
        """本连接的能力编辑目标：用户点选过的优先，否则落在用模型（再否则第一行）。"""
        ids = [str(row.get("id") or "") for row in models if str(row.get("id") or "")]
        remembered = self._edit_model_by_connection.get(self._connection_id, "")
        if remembered in ids:
            return remembered
        if in_use in ids:
            return in_use
        return ids[0] if ids else ""

    def _sync_model_list(self) -> None:
        """把草稿画到列表上，并把能力编辑器对准当前编辑目标。

        编辑目标默认是在用模型（首次进入时），用户点某行「编辑能力」后切到那一行，
        改默认/保存回执/重读都不把它拽回在用模型。传给列表与编辑器的都是同一份
        `_resolved_models`（用户 > provider > 目录的生效事实），同屏不会两套事实。
        未保存的编辑器草稿按 **(连接, 模型)** 记在 `ModelFactsEditor.edits` 里跨重画保留；
        `edits` 必须换一份 dict 传进 `reset`（它内部会替换自己的账）。
        """
        models = self._current_models()
        in_use = self._in_use_model_id()
        target = self._preferred_edit_model(models, in_use)
        self._edit_target_id = target
        self._loaded_model_id = in_use or (str(models[0].get("id") or "") if models else "")
        resolved = self._resolved_models(models)
        self.model_facts.set_protocol(str(self._current_connection().get("protocol") or ""))
        self.model_facts.reset(resolved, target,
                               connection=self._connection_id,
                               edits=dict(self.model_facts.edits),
                               known=self._catalog_facts(models))
        self._sync_facts_meta()
        self._sync_delete_row(resolved=resolved, edit_model=target)
        self._pin_model_heights()

    def select_edit_model(self, model_id: str) -> bool:
        """把能力编辑器对准某一行（K32 验收/键盘入口共用）；不写盘、不改 `assistantModelRef`。"""
        name = str(model_id or "").strip()
        if not name or name not in self.models():
            return False
        self._edit_model_by_connection[self._connection_id] = name
        self._edit_target_id = name
        self.model_list.set_edit_model(name)
        resolved = self._resolved_models()
        self.model_facts.set_protocol(str(self._current_connection().get("protocol") or ""))
        self.model_facts.reset(resolved, name,
                               connection=self._connection_id,
                               edits=dict(self.model_facts.edits),
                               known=self._catalog_facts())
        self._sync_facts_meta()
        self._sync_tab_order()
        return True

    def _reveal_model_caps(self) -> None:
        if self._caps_group.isHidden() or not hasattr(self, "model_scroll"):
            return
        self._pin_model_heights()
        bar = self.model_scroll.verticalScrollBar()
        target_y = self._caps_group.mapTo(self.model_scroll.widget(), QPoint(0, 0)).y()
        bar.setValue(max(0, min(bar.maximum(), int(target_y) - 6)))
        self.model_scroll.ensureWidgetVisible(self._caps_group.title_label, 0, 16)

    def _on_edit_model_requested(self, model_id: str) -> None:
        if self.select_edit_model(model_id):
            self._reveal_model_caps()
            QTimer.singleShot(80, self, self._reveal_model_caps)
            QTimer.singleShot(200, self, self._reveal_model_caps)

    def _sync_facts_meta(self) -> None:
        """目标行与「来源」行回显：数值/三态直接取编辑器当前生效 + 未落盘草稿。"""
        target = self._edit_target_id
        target_text = f"正在编辑：{target}" if target else "先选择要编辑的模型"
        self.facts_target_label.setText(target_text)
        self.facts_target_label.setToolTip(target_text)
        self.facts_target_label.setAccessibleName(target_text)
        if not target:
            self.facts_source_label.setText("")
            self.facts_source_label.setToolTip("")
            sync_height(self._facts_row)
            return
        facts = dict(self.model_facts._facts.get(target) or {})
        drafts = self.model_facts.edits.get((self._connection_id, target), {}) or {}
        for key, entry in drafts.items():
            if isinstance(entry, Mapping):
                facts[key] = dict(entry)
            else:
                facts.pop(key, None)

        def _word(key: str, *, numeric: bool = False) -> str:
            present = (model_caps.limit_value(facts, key) is not None if numeric
                       else model_caps.state_of(facts, key) is not None)
            source = model_caps.source_of(facts, key)
            if not present and source != model_caps.SOURCE_USER:
                return "未说明"
            return model_caps.SOURCE_LABELS.get(source, source)

        window_text = _word(model_caps.CONTEXT_WINDOW_KEY, numeric=True)
        if model_caps.limit_value(facts, model_caps.CONTEXT_WINDOW_KEY) is None:
            auto_value, auto_source = self.model_facts.window_fact()
            if auto_value is not None and model_caps.CONTEXT_WINDOW_KEY not in drafts:
                window_text = model_caps.SOURCE_LABELS.get(auto_source, auto_source)
        items = [
            ("图片", _word(model_caps.IMAGE_KEY)),
            ("工具", _word(model_caps.TOOL_KEY)),
            ("思考", _word(model_caps.THINKING_KEY)),
            ("窗口", window_text),
            ("输出", _word(model_caps.MAX_OUTPUT_TOKENS_KEY, numeric=True)),
        ]
        groups: list[tuple[str, list[str]]] = []
        by_source: dict[str, list[str]] = {}
        for label, source in items:
            if source not in by_source:
                by_source[source] = []
                groups.append((source, by_source[source]))
            by_source[source].append(label)
        source_text = "来源：" + " · ".join(
            f"{'、'.join(names)}（{source}）" for source, names in groups)
        detail_tip = " · ".join(f"{label}：{source}" for label, source in items)
        changed = source_text != self.facts_source_label.text()
        self.facts_source_label.setText(source_text)
        self.facts_source_label.setToolTip(detail_tip)
        if changed and hasattr(self, "model_flow"):
            self._pin_model_heights()
        else:
            sync_height(self._facts_row)

    def _sync_delete_row(self, *, resolved=None, edit_model: str | None = None) -> None:
        """删除入口的判据：**在用的那一行不给按钮**（沿用 B3 之前 `_sync_delete_row`）。"""
        self.model_list.set_models(
            self._resolved_models() if resolved is None else resolved,
            in_use=self._in_use_model_id(), edit_model=edit_model)
        self.model_list.place_actions(self._overview)
        self._sync_model_overview()
        self._sync_connection_overview()

    def _sync_model_rows_min_height(self) -> None:
        """把详情行最小高同步到真实换行 `heightForWidth`，保证组间距不被 HFW 差值挤偏。

        wordWrap 的 QLabel 其 `sizeHint` 高度按单行给，而窄宽下 `heightForWidth` 需要两行；
        行最小高（56）小于换行需求时 Fixed 行按旧 `sizeHint` 画高，外层 HFW 布局多分的像素
        就落成不一致的组间距（例如 16 变 19）。只抬最小高到换行需求并同步结算，不改列宽。
        """
        if getattr(self, "_in_row_minh_sync", False):
            return
        self._in_row_minh_sync = True
        try:
            for _ in range(3):
                changed = False
                for group in self.model_page.groups:
                    for row in group.rows:
                        w = row.width()
                        if w <= 0:
                            continue
                        want = max(theme.SETTINGS_ROW_MIN_H, math.ceil(row.heightForWidth(w)))
                        if row.minimumHeight() < want:
                            row.setMinimumHeight(want)
                            changed = True
                lay = self.model_flow.layout()
                if lay is not None:
                    lay.invalidate()
                    lay.activate()
                sync_height(self.model_flow)
                if not changed:
                    break
        finally:
            self._in_row_minh_sync = False

    def _sync_model_overview(self) -> None:
        # 摘要条的「切换模型」改的是全局 assistantModelRef，因此必须显示全局默认模型
        # 与它真正所属的连接，而不是当前正在浏览的连接（浏览 B 时不能把 B 说成默认连接）。
        reference = self._document().get("assistantModelRef") or {}
        g_cid = str(reference.get("connectionId") or "")
        g_mid = str(reference.get("modelId") or "")
        connections = self._document().get("connections") or []
        g_conn = next((c for c in connections if str(c.get("connectionId") or "") == g_cid), None)
        g_title = self._connection_title(g_conn) if g_conn else ""
        self.model_overview.sync_global_default(g_mid, g_title, has_models=bool(self.model_list.rows))

    def _sync_connection_overview(self) -> None:
        self.connection_combo.setVisible(False)
        self._sync_provider_rail()
        self._sync_detail_header()
        self._sync_tab_order()

    def _polish_facts_fields(self) -> None:
        """详情列内的能力编辑器排布：三态并排成一格，数值与档位行标签列对齐、错误置顶。"""
        facts = self.model_facts
        flayout = facts.layout()

        tristate_holder = QWidget(facts)
        tristate_holder.setObjectName("modelFactsTristateGrid")
        tgrid = QHBoxLayout(tristate_holder)
        tgrid.setContentsMargins(0, 0, 0, 0)
        tgrid.setSpacing(theme.SPACE_12)
        tristate_keys = (model_caps.IMAGE_KEY, model_caps.TOOL_KEY, model_caps.THINKING_KEY)
        first_tristate_idx = flayout.indexOf(facts._fields[tristate_keys[0]])
        for key in tristate_keys:
            row_widget = facts._fields[key]
            flayout.removeWidget(row_widget)
            vbox = row_widget.layout()
            hline = vbox.itemAt(0).layout() if vbox is not None and vbox.count() else None
            if hline is not None and hline.count() >= 2:
                label_widget = hline.itemAt(0).widget()
                control_widget = hline.itemAt(1).widget()
                hline.removeWidget(label_widget)
                vbox.insertWidget(0, label_widget)
                vbox.setSpacing(6)
                label_widget.setMinimumHeight(0)
                label_widget.setFixedHeight(22)
                label_widget.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
                control_widget.setMinimumWidth(64)
                control_widget.setMaximumWidth(16777215)
                control_widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
                control_widget.setProperty("modelFactCombo", True)
                hline.setContentsMargins(0, 0, 0, 0)
                hline.setSpacing(0)
                hline.setStretchFactor(control_widget, 1)
            row_widget.layout().setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
            tgrid.addWidget(row_widget, 1)
        flayout.insertWidget(max(0, first_tristate_idx), tristate_holder)
        self.tristate_grid_holder = tristate_holder

        for key, row_widget in facts._fields.items():
            if key in tristate_keys:
                continue
            vbox = row_widget.layout()
            hline = vbox.itemAt(0).layout() if vbox is not None and vbox.count() else None
            if hline is None or hline.count() < 2:
                continue
            label_widget = hline.itemAt(0).widget()
            control_widget = hline.itemAt(1).widget()
            hline.setStretchFactor(label_widget, 0)
            hline.setStretchFactor(control_widget, 1)
            hline.setSpacing(theme.SPACE_12)
            label_widget.setWordWrap(True)
            label_widget.setMinimumWidth(72)
            label_widget.setMaximumWidth(104)
            label_widget.setMinimumHeight(30)
            label_widget.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            hline.setAlignment(label_widget, Qt.AlignmentFlag.AlignTop)
            if key == model_caps.MAX_OUTPUT_TOKENS_KEY:
                label_widget.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            control_widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            row_widget.layout().setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)

        for row_widget in (facts.effort_decl_row, facts.effort_row):
            hline = row_widget.layout().itemAt(0).layout()
            lbl, ctrl = hline.itemAt(0).widget(), hline.itemAt(1).widget()
            hline.setStretchFactor(lbl, 0)
            hline.setStretchFactor(ctrl, 1)
            hline.setSpacing(theme.SPACE_12)
            lbl.setWordWrap(True)
            lbl.setMinimumWidth(72)
            lbl.setMaximumWidth(104)
            lbl.setMinimumHeight(30)
            lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            hline.setAlignment(lbl, Qt.AlignmentFlag.AlignTop)
            ctrl.setMinimumWidth(64)
            ctrl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            if ctrl is facts.effort_combo:
                ctrl.setProperty("modelFactCombo", True)
            row_widget.layout().setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)

        decl_widget = facts.effort_decl_checks[next(iter(facts.effort_decl_checks))].parentWidget()
        decl_widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        decl_widget.setMinimumWidth(0)

        facts.window_combo.setMinimumWidth(64)
        facts.window_edit.setMinimumWidth(64)
        facts.effort_combo.setMinimumWidth(64)
        win_label = facts._fields[model_caps.CONTEXT_WINDOW_KEY].findChild(
            QLabel, "assistant-settings-field-label")
        if win_label is not None:
            win_label.setText("上下文窗口")

        for widget in (facts.error_label, facts.hint, facts.auto_label):
            flayout.removeWidget(widget)
        flayout.insertWidget(0, facts.error_label)
        flayout.insertWidget(flayout.indexOf(facts.window_row) + 1, facts.auto_label)
        flayout.addWidget(facts.hint)
        flayout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)

    def _sync_tab_order(self) -> None:
        """Tab 顺序与主从详情流一致：供应商列表 → 详情动作 → 模型 → 高级配置 → 连接与密钥。"""
        actions = self.model_list
        inputs = [self.label_edit, self.provider_combo, self.base_url_edit,
                  self.protocol_combo, self.auth_combo]
        keys = [self.api_key_edit, self.inference_probe_check]
        toolbar = [actions.fetch_button, actions.add_button, actions.key_button, actions.add_edit]
        rows = []
        for row in actions.rows:
            rows.append(row)
            for button in (row.edit_button, row.default_button, row.delete_button):
                if button is not None:
                    rows.append(button)
        facts = [*(getattr(self.model_facts, "tristate_combos", {}) or {}).values(),
                 getattr(self.model_facts, "window_combo", None),
                 getattr(self.model_facts, "window_clear_button", None),
                 getattr(self.model_facts, "window_edit", None),
                 *(getattr(self.model_facts, "effort_decl_checks", {}) or {}).values(),
                 getattr(self.model_facts, "effort_combo", None)]
        confirm = [actions.confirm_button, actions.cancel_button]
        provider_rows = list(self.provider_rail.rows) if hasattr(self, "provider_rail") else []
        # 视觉顺序：左栏内「添加服务商」在所有供应商行上方，Tab 顺序与之一致
        order = ([self.add_connection_button] + provider_rows
                 + [self.model_overview.switch_button]
                 + toolbar + rows + confirm + facts + inputs + keys + [self.test_button]
                 + [self.retry_button, self.rebase_button, self.save_key_button])
        chain: list[QWidget] = []
        seen: set[int] = set()
        for widget in order:
            if not isinstance(widget, QWidget) or id(widget) in seen:
                continue
            seen.add(id(widget))
            chain.append(widget)
        for first, second in zip(chain, chain[1:], strict=False):
            QWidget.setTabOrder(first, second)

    def _show_switch_model_menu(self) -> None:
        """详情顶部「切换模型」下拉：列出当前浏览供应商的模型，把所选模型设为全局默认（CAS）。"""
        menu = QMenu(self)
        self._switch_menu = menu
        in_use = self._in_use_model_id()
        current_act = None
        for model_id in self.models():
            act = menu.addAction(model_id)
            act.setCheckable(True)
            act.setChecked(model_id == in_use)
            if model_id == in_use:
                current_act = act
            act.triggered.connect(lambda _checked=False, m=model_id: self._on_default_requested(m))
        if current_act is not None:
            menu.setActiveAction(current_act)
        btn = self.model_overview.switch_button
        if menu.isEmpty():
            act = menu.addAction("这家还没有模型")
            act.setEnabled(False)
        menu.aboutToHide.connect(lambda: setattr(self, "_switch_menu", None))
        menu.popup(btn.mapToGlobal(btn.rect().bottomLeft() + QPoint(0, 4)))

    def _focus_next_model(self) -> None:
        target = next((row for row in self.model_list.rows
                       if row.model_id != self.model_list.in_use),
                      self.model_list.rows[0] if self.model_list.rows else None)
        if target is not None:
            self.model_list.focus_row(target.model_id)

    def _focus_key(self) -> None:
        self.api_key_edit.setFocus(Qt.FocusReason.OtherFocusReason)
        self.model_scroll.ensureWidgetVisible(self.api_key_edit)

    def _focus_key_trigger(self) -> None:
        trigger = self.model_list.key_button
        if trigger.isHidden():
            trigger = self.model_list.add_button
        trigger.setFocus(Qt.FocusReason.OtherFocusReason)
        self.model_scroll.ensureWidgetVisible(trigger)

    def _pin_model_heights(self) -> None:
        """布局变化后失效整条尺寸缓存并同步结算一次（不在中间帧写死组/行最小高）。"""
        if getattr(self, "_in_pin_model_heights", False) or not hasattr(self, "model_flow"):
            return
        self._in_pin_model_heights = True
        try:
            for node in (self.model_flow, *self.model_page.groups, self.model_list):
                if node.layout() is not None:
                    node.layout().invalidate()
                node.updateGeometry()
            sync_height(self.model_flow)
        finally:
            self._in_pin_model_heights = False

    def _sync_model_density(self) -> None:
        if getattr(self, "_in_model_density", False):
            return
        self._in_model_density = True
        try:
            for row in self.model_list.rows:
                row._sync_row_height(defer=False)
            self._pin_model_heights()
        finally:
            self._in_model_density = False

    def eventFilter(self, watched, event):  # noqa: N802 - Qt API
        if event.type() == QEvent.Type.Resize and watched is getattr(self, "model_split_host", None):
            compact_rail = watched.width() < 600
            if getattr(self, "_rail_compact", None) != compact_rail:
                self._rail_compact = compact_rail
                self.provider_rail.setFixedWidth(164 if compact_rail else provider_flow.RAIL_WIDTH)
        if event.type() == QEvent.Type.Resize and watched is self.model_scroll.viewport():
            self._sync_model_density()
        if (watched is getattr(self, "api_key_edit", None)
                and event.type() == QEvent.Type.KeyPress
                and event.key() == Qt.Key.Key_Escape):
            self._focus_key_trigger()
            return True
        return super().eventFilter(watched, event)

    def _sync_model_footer_visibility(self) -> None:
        actions = (self.unsaved_mark, self.save_key_button)
        self.model_footer.setVisible(any(not widget.isHidden() for widget in actions))

    def _clear_probe_retry(self) -> None:
        self._probe_retry_purpose = ""
        if not self.retry_button.isHidden():
            self.retry_button.hide()
            sync_height(self.retry_button)
        self._sync_model_footer_visibility()

    def _update_probe_retry(self, result) -> None:
        kind = str(getattr(result, "kind", "") or "")
        if bool(getattr(result, "ok", False)) or kind == "cancelled":
            self._clear_probe_retry()
            return
        purpose = self._probe_purpose
        self._probe_retry_purpose = purpose
        label = _PROBE_RETRY_FETCH if purpose == "fetch" else _PROBE_RETRY_TEST
        self.retry_button.setText(label)
        self.retry_button.setToolTip(f"{label}：重试上一次探测")
        self.retry_button.setAccessibleName(label)
        if self.retry_button.isHidden():
            self.retry_button.show()
            sync_height(self.retry_button)
        self._sync_model_footer_visibility()

    def _on_retry_probe(self) -> None:
        if self._probe_thread is not None:
            return
        purpose = self._probe_retry_purpose or self._probe_purpose
        if purpose == "fetch":
            self._on_fetch_models()
        else:
            self._on_test_connection()

    def _on_default_requested(self, model_id: str) -> None:
        if not self.set_default_model(model_id):
            return
        self._persist_document(settings_copy.MODEL_DEFAULT_SET.format(model=model_id))

    def _on_model_added(self, model_id: str) -> None:
        if not self.add_model(model_id):
            return
        self._persist_document(settings_copy.MODEL_NEW_MODEL.format(model=model_id))

    # ---- 服务商 ------------------------------------------------------------
    def _sync_protocol_row(self) -> None:
        """「接口格式」那一行只在服务商=自定义时出现（规格 §1.2 组 1）。

        行藏了，组内那条发丝线也要跟着收——`_sync_separators` 是这条规则的唯一实现，
        否则会在「接口地址」后面并排留下两条 1px 线。

        藏起来要顺手结算组高：行是 `Fixed` 策略，`setVisible(False)` 只让行自己重排，
        「服务商」组那一格缓存还是带这一行的高（实测 287 而不是 238，要 2 轮
        `processEvents` 才收），组底就多出约 49px 死白。见 `settings_rows.sync_height`。
        """
        protocol, _ = self.provider_combo.currentData()
        row = self._protocol_row
        wanted = not protocol
        flipped = row.isHidden() == wanted
        row.setVisible(wanted)
        _sync_separators(self._connection_rows, self._connection_separators)
        if flipped:
            row.sync_height()
        if hasattr(self, "_connection_group"):
            self._connection_group.sync_height()
        self._sync_detail_header()

    def _sync_detail_for_provider(self, preset: bool) -> None:
        """选「自定义」时替用户展开接入细节，换回预设时替用户收起来。

        折叠态是默认（用户口径「点进去才展开这一家的细节」），所以展开只发生在**真的
        需要挑接口格式**那一次；这算产品替用户翻的，记在 `_details_auto_opened` 上，
        用户自己点开的折叠区不会被这一条关掉。

        进页读一条已存的服务商不走这里（`_loading` 期间不许动折叠态）：一打开设置就
        把细节顶开，等于把首屏又堆满。
        """
        group = self._connection_group
        if preset:
            if self._details_auto_opened:
                group.set_detail_open(False)
                self._details_auto_opened = False
            return
        if not group.detail_open():
            group.set_detail_open(True)
            self._details_auto_opened = True

    def _select_provider(self) -> None:
        protocol, url = self.provider_combo.currentData()
        if not self._loading and self._current_connection():
            self._sync_detail_for_provider(bool(protocol))
        self._sync_protocol_row()
        self._sync_auth_choices()
        if protocol and not self._loading:
            self.base_url_edit.setText(url)
        self._sync_detail_header()

    def _selected_protocol(self) -> str:
        preset, _ = self.provider_combo.currentData()
        return preset or self.protocol_combo.currentData()

    def _sync_auth_choices(self) -> None:
        index = self.auth_combo.findData(AUTH_MODE_NONE)
        if self._selected_protocol() == "openai_chat":
            if index < 0:
                self.auth_combo.addItem(dict(AUTH_MODE_CHOICES)[AUTH_MODE_NONE], AUTH_MODE_NONE)
        elif index >= 0:
            self.auth_combo.removeItem(index)

    def _selected_auth_mode(self) -> str:
        """「认证方式」下拉现在的值（只有两个拼写；认不出就是文档默认那一档）。"""
        mode = str(self.auth_combo.currentData() or AUTH_MODE_DEFAULT)
        return mode if mode in dict(AUTH_MODE_CHOICES) else AUTH_MODE_DEFAULT

    @staticmethod
    def _connection_title(connection) -> str:
        """下拉上那一家怎么说：**名字 · N 个模型**（名字认不出来时补上地址）。

        名字优先取文档里的 `label`——鱼群页的角色行与模型下拉也用同一个字段当显示名
        （`fish_settings.connection_label`），一处起名、处处同名。没有 `label` 时才退回
        "认得出的服务商 / 自定义"，并补上地址：那时名字本身分不开两家自己填的服务商。

        2026-11-24：原来一行固定是"名字 · 主机 · N 个模型"，而主机几乎总是同一家的同一
        个域名——三段里两段是给排查用的。现在只留用户要回答的两件事：哪一家、它有
        几个模型。
        """
        from urllib.parse import urlparse

        url = str(connection.get("baseUrl") or "")
        known = (
            ("api.deepseek.com", "DeepSeek"),
            ("api.openai.com", "OpenAI"),
            ("api.anthropic.com", "Anthropic"),
            ("generativelanguage.googleapis.com", "Gemini"),
        )
        host = urlparse(url).netloc
        label = str(connection.get("label") or "").strip()
        count = settings_copy.MODEL_CONNECTION_COUNT.format(
            n=len(connection.get("models") or []))
        if label:
            return " · ".join((label, count))
        name = next((label for domain, label in known if domain in host),
                    settings_copy.MODEL_CONNECTION_CUSTOM)
        return " · ".join((name, count))

    # ---- 读 ----------------------------------------------------------------
    def _render_models(self, *, preferred_connection_id: str | None = None) -> None:
        draft = self._draft(PAGE_MODELS)
        connections = draft.document.get("connections") or []
        reference = draft.document.get("assistantModelRef") or {}
        selected = {}
        if preferred_connection_id:
            selected = next((row for row in connections
                             if row.get("connectionId") == preferred_connection_id), {})
        if not selected:
            selected = next((row for row in connections
                             if row.get("connectionId") == reference.get("connectionId")),
                            connections[0] if connections else {})
        self._clear_probe_retry()
        self.connection_combo.clear()
        for connection in connections:
            title = self._connection_title(connection)
            index = self.connection_combo.count()
            self.connection_combo.addItem(
                title, str(connection.get("connectionId") or ""))
            address = str(connection.get("baseUrl") or "").strip()
            self.connection_combo.setItemData(
                index, title + (f"\n{address}" if address else ""),
                Qt.ItemDataRole.ToolTipRole)
        connection_id = str(selected.get("connectionId") or "conn:default")
        self.connection_combo.setCurrentIndex(max(0, self.connection_combo.findData(connection_id)))
        # 整页重读 = **以服务端那份为准**（首次进页 / 拆掉的冲突之后）：草稿一并丢掉。
        # 留着它们就会在屏幕上摆一个与文档不一样、却没有任何标记指出的值。换连接不走这
        # 条路——那条路要保住本连接的那几笔。
        self.model_facts.edits.clear()
        self._load_connection(connection_id)
        self._forget_conflict()
        self.model_list.clear_delete()
        self._sync_unsaved()

    def _load_connection(self, connection_id: str) -> None:
        draft = self._draft(PAGE_MODELS)
        connections = draft.document.get("connections") or []
        current = next((row for row in connections
                        if row.get("connectionId") == connection_id), {})
        self._connection_id = connection_id or "conn:default"
        self._clear_probe_retry()
        self.model_list.clear_delete()
        self.model_list.clear_add()
        self._loading = True
        protocol = str(current.get("protocol") or "openai_chat")
        self.base_url_edit.setText(str(current.get("baseUrl") or ""))
        self._credential_ref = str(current.get("credentialRef") or "")
        self.api_key_edit.clear()
        self._sync_key_status()
        matched = self.provider_combo.count() - 1
        for index in range(self.provider_combo.count() - 1):
            if self.provider_combo.itemData(index) == (protocol, self.base_url_edit.text()):
                matched = index
                break
        self.provider_combo.setCurrentIndex(matched)
        self.protocol_combo.setCurrentIndex(max(0, self.protocol_combo.findData(protocol)))
        # 认证方式：文档里没有这一格就是 `bearer`（旧连接一字不变），认不出的值也不猜——
        # 落到默认那一项，写盘时按"没有这一格"处理（服务端本来就会拒这种值）。
        stated_auth = str(current.get("authMode") or AUTH_MODE_DEFAULT).strip().lower()
        self.auth_combo.setCurrentIndex(max(0, self.auth_combo.findData(stated_auth)))
        self._loading = False
        self._facts_pending = False
        with height_batch():
            # 已有连接默认只展示概览（首屏干净）；首次接入（还没有任何连接）直接展开接入参数。
            # 切换到「自定义」时的自动展开在 `_select_provider`，不在这里。
            if current:
                self._connection_group.set_detail_open(False)
                self._details_auto_opened = False
            else:
                self._sync_detail_for_provider(False)
            self.label_edit.setText(str(current.get("label") or ""))
            self._sync_protocol_row()
            self._sync_model_list()
            self._sync_unsaved()
            self._sync_provider_rail()
            self._sync_detail_header()
        if hasattr(self, "model_scroll") and self.model_scroll.verticalScrollBar() is not None:
            self.model_scroll.verticalScrollBar().setValue(0)
        self._sync_model_rows_min_height()
        self._sync_status_ownership()

    # ---- 写（只写草稿）-----------------------------------------------------
    def _capture_current_connection(self) -> dict:
        """把当前表单捕获回它自己的连接；其它连接不经过这张表单一概不碰。

        模型清单来自草稿（`_current_models`），本函数只把能力声明编辑器里那几笔改动
        合并进去（`ModelFactsEditor.apply`）——**不新增、不删除任何模型**：增删各有自己
        的入口（`添加模型` / 行级 `删除`），保存不是第三个。
        """
        draft = self._draft(PAGE_MODELS)
        document = dict(draft.document)
        connections = [dict(row) for row in (document.get("connections") or [])]
        position = next((index for index, row in enumerate(connections)
                         if row.get("connectionId") == self._connection_id), -1)
        current = dict(connections[position]) if position >= 0 else {}
        current["protocol"] = self._selected_protocol()
        current["baseUrl"] = self.base_url_edit.text().strip()
        current["connectionId"] = self._connection_id or "conn:default"
        label_text = self.label_edit.text().strip() if hasattr(self, "label_edit") else ""
        if label_text:
            current["label"] = label_text
        else:
            current.pop("label", None)
        # 认证方式：只有显式「不认证」才写进文档，其余情况**整格不写**——"没有这一格"逐字
        # 就是 `bearer` 默认，所以用旧版本保存过的连接再保存一遍，与保存之前完全相同。
        # 藏着的旧值也在这里一并去掉：接口格式换到另外三种、或者用户改回「带密钥」之后，
        # 文档里留一个屏幕上看不见的 `none` 只会让下一次保存被服务端整份拒掉。
        if self._selected_auth_mode() == AUTH_MODE_NONE:
            current["authMode"] = AUTH_MODE_NONE
        else:
            current.pop("authMode", None)
        if self._credential_ref.strip():
            current["credentialRef"] = self._credential_ref.strip()
        # 显式点名连接的缘由：捕获的那条连接与应用的草稿必须是同一本账。编辑器自己也
        # 记得当前连接，但那要靠"最后一次 `select` 恰好是它"；这里不靠巧合。
        rows = self.model_facts.apply(list(current.get("models") or []),
                                     connection=self._connection_id)
        # 保存时把**目录知道的**那几格补进文档（只补空缺：用户填过的一律不动）。
        # 为什么写进文档：模型事实只有一处真源（`facts`），运行时与角色 provider 读的就是
        # 它；留在内存里等于让"界面看着有窗口、实际启动时没有"。目录更新**不**回写这里
        # ——下次打开页面看到的是文档里的旧值，那是那一轮保存时的事实，不是被改写的。
        current["models"], _filled = model_caps.merge_rows(
            rows, catalog=self._catalog_facts(rows))
        if position >= 0:
            connections[position] = current
        else:
            connections.append(current)
        document["connections"] = connections
        draft.document = document
        return document

    def _on_connection_selected(self, index: int) -> None:
        if self._loading or index < 0:
            return
        connection_id = str(self.connection_combo.itemData(index) or "")
        if not connection_id or connection_id == self._connection_id:
            return
        if self.api_key_edit.text().strip():
            self.connection_combo.setCurrentIndex(self.connection_combo.findData(self._connection_id))
            self._set_model_status(settings_copy.MODEL_KEY_FIRST_SWITCH, tone="warn")
            if not self.save_key_button.isHidden():
                self.save_key_button.setFocus(Qt.FocusReason.OtherFocusReason)
            return
        shown = self.connection_combo.itemText(index) or connection_id
        self._capture_current_connection()
        self._load_connection(connection_id)
        # 换一家也是一次改动：先把**原来那一家**的表单捕获回它自己（上一行），再写盘。
        # 于是"在 A 上填了两格、直接换到 B"这一笔不会丢，也不会被记到 B 头上。
        default_model = str((self._document().get("assistantModelRef") or {}).get("modelId") or "")
        ticket = self._persist_document(
            _connection_switch_text(shown, default_model, saved=True))
        if ticket is None:
            # 只换了眼前这一家、文档一个字节都没变：不伪造写盘回执，直接说清切到了哪一家。
            self._pending_status_text = ""
            self._set_model_status(
                _connection_switch_text(shown, default_model), tone="", conn_id=connection_id)

    def _on_add_connection(self) -> None:
        if self.api_key_edit.text().strip():
            self._set_model_status(settings_copy.MODEL_KEY_FIRST_ADD, tone="warn")
            if not self.save_key_button.isHidden():
                self.save_key_button.setFocus(Qt.FocusReason.OtherFocusReason)
            return
        import uuid

        document = self._capture_current_connection() if self._current_connection() else self._document()
        connection_id = f"conn:{uuid.uuid4().hex}"
        _, protocol, url = PROVIDER_PRESETS[0]
        document["connections"] = [*(document.get("connections") or []), {
            "connectionId": connection_id, "protocol": protocol, "baseUrl": url, "models": [],
        }]
        self._local_added_connections.add(connection_id)
        self._load_connection(connection_id)
        # 新加的这一家还没选过是哪一家：把接入细节展开，用户一进来看得见地址与「常用
        # 服务商」这两格——否则首屏只有"未填地址 · 0 个模型"，没地方下手。
        self._connection_group.set_detail_open(True)
        self.provider_combo.setFocus()
        self._persist_document(settings_copy.MODEL_NEW_CONNECTION)

    def _on_facts_edited(self) -> None:
        """能力与窗口那一行有改动：只记"有一笔等写入"，**不**在打字期间写盘。

        数值框每敲一个键都会发一次 `edited`；真正的写盘落在失焦 / 回车（`editingFinished`）
        或预设下拉选中的那一刻——见 `_on_facts_commit`。一次按键一次 PATCH 是不可接受的。
        """
        self._facts_pending = True
        self._sync_facts_meta()

    def _on_facts_commit(self) -> None:
        """打完了（或选完预设）才写：**填坏了不写**，行内已经说了原因。"""
        if not self._facts_pending:
            return
        self._facts_pending = False
        if self.model_facts.error_label.text().strip():
            return
        self._persist_document()

    def _sync_key_status(self) -> None:
        pending = bool(self.api_key_edit.text().strip())
        saved = bool(self._credential_ref.strip())
        text = (settings_copy.MODEL_KEY_PENDING if pending else
                settings_copy.MODEL_KEY_SAVED if saved else settings_copy.MODEL_KEY_MISSING)
        self.key_status.setText(text)
        self.key_status.setAccessibleName(settings_copy.MODEL_KEY_TITLE)
        self.key_status.setAccessibleDescription(text)
        tone = "ok" if (saved and not pending) else ("warn" if pending else "")
        if self.key_status.property("tone") != tone:
            self.key_status.setProperty("tone", tone)
            self.key_status.style().unpolish(self.key_status)
            self.key_status.style().polish(self.key_status)
        self._sync_model_overview()
        self._sync_detail_header()
        self._sync_provider_rail()

    def _sync_unsaved(self) -> None:
        """页脚那条标记现在只说一件事：**这一格里的密钥还没写进系统**。

        文档改动是即时生效的（改完就写盘），所以"未保存的改动"不再存在；没有待写密钥时
        这条标记一个字都不出现。写完密钥（或清空那一格、换一条连接）它就跟着消失。
        """
        pending = bool(self.api_key_edit.text().strip())
        self.unsaved_mark.setText(settings_copy.MODEL_KEY_UNSAVED if pending else "")
        mark = self.unsaved_mark
        wanted = bool(mark.text())
        flipped = mark.isHidden() == wanted
        mark.setVisible(wanted)
        if flipped:
            # 页脚条缓存了带标记的高（实测 81 而不是 61，要 3 轮 `processEvents` 才收）。
            # 见 `settings_rows.sync_height`。
            sync_height(mark)
        # 页脚那枚「保存密钥」跟着同一件事显隐：框里没字时它**不存在**（不是灰着），
        # 所以这一页上没有可点的「保存」。
        self.save_key_button.setVisible(pending)
        if flipped:
            sync_height(self.save_key_button)
        self._sync_model_footer_visibility()

    # ---- 危险动作：删模型（规格 §3.1）--------------------------------------
    def _ask_delete_model(self, model_id: str) -> None:
        """危险动作的第一步：**页内确认条**，就摆在被删的那几行下面。

        不是新窗口、不是 `QMessageBox`（用户口径：一切都在这一页里）。文案承担全部解释
        义务（`settings_copy.MODEL_DELETE_CONFIRM`）：点名目标 + 说清不可自动恢复。
        在用的模型连入口都不给，所以这里也拒绝它。
        """
        name = str(model_id or "").strip()
        if not name or name == self._in_use_model_id():
            return
        self.model_list.ask_delete(name)

    def _on_delete_confirmed(self, model_id: str) -> None:
        """确认之后就从草稿移除**并立刻写盘**：这一页没有第二个动作可以等。"""
        name = str(model_id or "").strip()
        if not name:
            return
        self._store_models([row for row in self._current_models()
                            if str(row.get("id") or "") != name])
        self._sync_model_list()
        self._persist_document(settings_copy.MODEL_DELETE_DONE.format(model=name))

    def _on_delete_cancelled(self) -> None:
        self._sync_unsaved()
        self._set_model_status(settings_copy.MODEL_DELETE_CANCELLED)

    def _start_probe(self, *, purpose: str, inference: bool) -> None:
        """一次真实探测：**读列表**（`purpose="fetch"`）或**按开关验推理**（`"test"`）。

        两条指令共用同一条线程与同一套收口（`_probe_result` / `_probe_finished`），差别
        只有 `inferenceProbe` 与"请求中说哪句话"。抽到一处是因为"获取模型不许顺手推理"
        这条口径只能有一个实现——旧实现在取模型时把用户的复选框临时关掉再打开，那一瞬间
        屏幕上的开关与真实请求不是一件事。
        """
        if self._probe is None:
            self._set_model_status(settings_copy.MODEL_PROBE_UNAVAILABLE, tone="fail")
            return
        if self._probe_thread is not None:
            return
        self._probe_purpose = purpose
        self._clear_probe_retry()
        # P2 #9：地址先规范化再回填（用户只给 base host 也行，写明的路径原样保留）；
        # 只有服务商=自定义（协议还没定）时才给候选，让探测自己认出是哪一种协议。
        base_url = normalize_base_url(self.base_url_edit.text())
        if base_url and base_url != self.base_url_edit.text().strip():
            self.base_url_edit.setText(base_url)
        preset, _ = self.provider_combo.currentData()
        authenticated = self._selected_auth_mode() != AUTH_MODE_NONE
        target = {
            "protocol": self._selected_protocol(),
            "baseUrl": base_url,
            "authMode": self._selected_auth_mode(),
            "credentialRef": self._credential_ref.strip() if authenticated else "",
            "apiKey": self.api_key_edit.text().strip() if authenticated else "",
            "modelId": self._loaded_model_id or "",
            "inferenceProbe": bool(inference),
        }
        # 自动识别只读列表。带模型的提问可能计费，只试当前选中的接口格式。
        if not preset and authenticated and not (inference and target["modelId"]):
            target["protocolCandidates"] = AUTO_PROTOCOL_ORDER
        self._probe_connection_id = self._connection_id  # 探测期间可能被切走，用于核对
        self._probe_serial += 1
        token = self._probe_serial
        self._probe_binding = {
            "token": token,
            "connection_id": self._connection_id,
            "endpoint": base_url,
            "protocol": target["protocol"],
            "generation": self._edit_generation,
        }
        if purpose == "fetch":
            self.model_list.set_busy(True)
            self.test_button.setEnabled(False)
            # busy 由按钮（获取中…/测试中…）单一呈现，状态行清掉旧回执不重复念同一句（槽位保留不跳动）。
            self._set_model_status("")
        else:
            self.model_list.fetch_button.setEnabled(False)
            self.test_button.setText(probe_copy.PROBE_TEST_PENDING)
            self.test_button.setEnabled(False)
            self._set_model_status("")
        thread = _ProbeThread(self._probe, target, None, token=token)
        self._probe_thread = thread
        thread.result_ready.connect(self._probe_result, Qt.ConnectionType.QueuedConnection)
        # 直连窗口绑定方法（无 lambda 自环、不额外强捕获 thread）；槽内用 sender() 辨明来源线程。
        thread.finished.connect(self._probe_finished, Qt.ConnectionType.QueuedConnection)
        thread.start()

    def _on_fetch_models(self) -> None:
        """只获取模型目录：这一趟**不开**推理探测（不为此多计一次费）。"""
        self._start_probe(purpose="fetch", inference=False)

    def _on_test_connection(self) -> None:
        """真的发一次请求；不发就报"没发"。"""
        self._start_probe(purpose="test", inference=self.inference_probe_check.isChecked())

    def _shutdown_live_for_tests(self) -> None:
        """测试收口：取消并等待本窗当前的探测线程，然后放手（窗口即将被拆掉）。

        测试用 `deleteLater()` 销毁顶层窗口，**不走** `closeEvent` / `done`，那两条
        只负责取消的 `closeEvent` 因此都轮不到；而 `QThread::~QThread` 见到仍在跑的线程
        会 `qFatal`。所以销毁之前必须在这里把线程收掉。等不到也不留悬念：线程没有
        Qt 父对象，窗口析构不会连带删它，结果由 `shutdown_live_probes` 兜底。
        """
        # 测试 seam：仅供测试注入，产品侧无调用
        thread = self._probe_thread
        if thread is None:
            return
        self._probe_thread = None
        self._probe_binding = None
        thread.cancelled.set()
        if shiboken6.isValid(thread) and not thread.wait(2000):
            log.warning("测试收口探测线程 2s 未退出，继续由 _LIVE_PROBES 钉住直到 OS 线程结束")

    def merge_discovered_models(self, models, *, facts=None) -> int:
        """把 `/models` 合并进当前连接草稿：**id + 端点自己报的 facts**。

        `facts` 是 `ProbeResult.facts`（``[{"id": …, "facts": {...}}]``，`source=provider`）。
        合并规则只有一条 `model_caps.merge_facts`：**用户显式值永不被覆盖**，端点回报可以
        改掉旧的端点/目录值，目录只补空缺。只有 id 的端点（OpenAI 官方 / Anthropic）就
        只加行——它们的 `/models` 客观不给窗口，这里不许编一个。

        返回"这一次真的新增了几个"（`0` = 远端清单都在本地了）。"只加不减"这条语义
        没变：已有的行原样留在原位，只有不认识的模型被追加进来。
        """
        draft = self._draft(PAGE_MODELS)
        connections = list(draft.document.get("connections") or [])
        position = next((index for index, row in enumerate(connections)
                         if row.get("connectionId") == self._connection_id), 0)
        current = dict(connections[position]) if connections else {
            "connectionId": self._connection_id,
            "protocol": self._selected_protocol(),
            "baseUrl": self.base_url_edit.text().strip(),
        }
        rows = list(current.get("models") or [])
        known = {str(row.get("id") or "") for row in rows}
        persisted_rows = {}
        for persisted_conn in (self._persisted.get(PAGE_MODELS) or {}).get("connections") or []:
            if persisted_conn.get("connectionId") == self._connection_id:
                persisted_rows = {
                    str(row.get("id") or ""): row.get("facts") or {}
                    for row in persisted_conn.get("models") or []}
                break
        reported = {str(item.get("id") or ""): item.get("facts") or {}
                    for item in (facts or ()) if isinstance(item, Mapping)}
        added = 0
        added_ids: set[str] = set()
        for model_id in sorted({str(item).strip() for item in models if str(item).strip()}):
            if model_id in known:
                continue
            rows.append({"id": model_id, "facts": {
                key: {"state": "unknown", "source": model_caps.SOURCE_ABSENT}
                for key in model_caps.CONTRACT_KEYS
            }})
            added += 1
            added_ids.add(model_id)
        # 端点自己报的窗口/输出/能力并进每一行（含已有的行）：用户说过的话不动。
        rows, filled = model_caps.merge_rows(rows, provider=reported)
        # 回执里的「更新了多少个模型」按**盘上基线**与合并结果的差异算：既覆盖这一轮
        # `merge_rows` 的改动，也覆盖上次写失败后留下的、这次才落盘的差异；无差异才是 0。
        updated = sum(
            1 for row in rows
            if (model_id := str(row.get("id") or "")) not in added_ids
            and model_id in persisted_rows
            and (row.get("facts") or {}) != persisted_rows[model_id])
        self._last_discovery_updated = updated
        self._last_discovery_ticket = None
        if added or filled:
            rows.sort(key=lambda row: str(row.get("id") or "").casefold())
            current["models"] = rows
            if connections:
                connections[position] = current
            else:
                connections = [current]
            draft.document["connections"] = connections
        self._sync_model_list()
        # 只要 `merge_rows` 真的改了事实（新增或既有模型 facts 变化），或草稿相对盘上
        # 基线仍有未落盘的差异（上次写失败/冲突留下的），就走同一条串行 CAS 写盘。
        # 两者都没有才不写：自动发现每次进页都会跑，不能"页面自己动了东西"。
        # 冲突未解时由用户按「以我的为准再存」决定，不自动重发同一笔过期基线。
        needs_write = bool(added or filled)
        drifted = self._document() != self._persisted.get(PAGE_MODELS)
        self._last_discovery_attempted = bool(
            (needs_write or drifted) and self._conflict is None)
        if self._last_discovery_attempted:
            self._last_discovery_ticket = self._persist_document()
        return added

    def _probe_binding_matches(self, token=None) -> bool:
        if token is None:
            return False
        if hasattr(self, "_probe_connection_id") and self._probe_connection_id != self._connection_id:
            return False
        binding = self._probe_binding
        if not isinstance(binding, Mapping):
            return False
        if binding.get("token") != token:
            return False
        if binding.get("connection_id") != self._connection_id:
            return False
        if normalize_base_url(self.base_url_edit.text()) != binding.get("endpoint"):
            return False
        if self._selected_protocol() != binding.get("protocol"):
            return False
        return self._edit_generation == binding.get("generation")

    @Slot(object, object)
    def _probe_result(self, result, token=None):
        if self._probe_closing:
            return
        if not self._probe_binding_matches(token):
            current_token = (getattr(self._probe_thread, "token", None)
                             if self._probe_thread is not None else None)
            if self._probe_thread is None or current_token == token:
                self._clear_probe_retry()
                self._set_model_status(settings_copy.MODEL_PROBE_IGNORED, tone="warn")
            return
        self._update_probe_retry(result)
        self._adopt_probe_receipt(result)
        models = [str(item) for item in (getattr(result, "models", ()) or ())]
        self._last_discovery_ticket = None
        if models:
            added = self.merge_discovered_models(
                models, facts=getattr(result, "facts", ()) or ())
            updated = self._last_discovery_updated
        else:
            added = 0
            updated = 0
            self._last_discovery_attempted = False
            if (getattr(result, "ok", False) and self._conflict is None
                    and self._document() != self._persisted.get(PAGE_MODELS)):
                self._last_discovery_attempted = True
                self._last_discovery_ticket = self._persist_document()
        ticket = self._last_discovery_ticket
        text, kind, _tried = self._probe_status_text(
            result, added=added, returned=len(models), updated=updated)
        # 「获取模型」的非失败成功回执（含仅读列表成功）用平静绿字；显式「连接测试」原语气不变。
        base_tone = probe_copy.tone_for(kind)
        tone = ("ok" if (self._probe_purpose == "fetch" and base_tone != "fail")
                else base_tone)
        if self._last_discovery_attempted and ticket is not None:
            # 发现触发的写盘在后台：先留 pending，并把回执绑定到这真实一笔写入票据，
            # 其它写入（此前排队或随后切换连接）的回执不能消费它。
            read = (probe_copy.PROBE_LIST_READ if kind == "list_only"
                    else probe_copy.result_text(result))
            self._probe_pending_context = {
                "result": result,
                "read": read,
                "text": text,
                "tone": tone,
                "ticket": ticket,
                "connection_id": self._connection_id,
            }
            self._set_pending_status(f"{read}\n{_SAVING_TEXT}", conn_id=self._connection_id)
            return
        if (self._last_discovery_attempted
                and self._document() != self._persisted.get(PAGE_MODELS)):
            read = (probe_copy.PROBE_LIST_READ if kind == "list_only"
                    else probe_copy.result_text(result))
            self._set_model_status(f"{read}\n{self.status.text()}", tone="warn")
            return
        if self._conflict is not None:
            return
        self._set_model_status(text, tone=tone, conn_id=self._connection_id)

    def _probe_status_text(self, result, *, added: int, returned: int, updated: int):
        """探测结果那句话 + kind + tried（成功/失败/待写三种出口共用一份口径）。"""
        if self._probe_purpose == "fetch":
            text = probe_copy.fetch_text(
                result, added=added, returned=returned, updated=updated)
        else:
            # 「测一下」不报"新增了几个"：它问的是"这个地址这一套通不通"，不是清单同步。
            text = probe_copy.result_text(result)
        kind = getattr(result, "kind", "")
        tried = getattr(result, "tried", ()) or ()
        if (kind in ("unauthorized", "not_found") and len(tried) > 1
                and not self._protocol_row.isHidden()):
            text += f"也可以核对「{settings_copy.MODEL_PROTOCOL_TITLE}」。"
        return text, kind, tried

    def _finish_probe_write_context(self, outcome: str, failure: str = "",
                                    *, ticket: int | None = None, write_ui: bool = True) -> bool:
        context = self._probe_pending_context
        if not context:
            return False
        if ticket is not None and context.get("ticket") != ticket:
            return False
        self._probe_pending_context = None
        if context.get("connection_id") not in (None, self._connection_id) or not write_ui:
            return True
        if outcome == "committed":
            self._set_model_status(context["text"], tone=context["tone"])
            return True
        self._set_model_status(f"{context['read']}\n{failure or self.status.text()}", tone="warn")
        return True

    def _adopt_probe_receipt(self, result) -> None:
        """把探测层**实际用了**的地址与接口格式回填到界面，并写进草稿里的同一条连接。

        成功探测识别出的格式与规范化地址必须跟模型合并进入同一份 CAS 文档；失败时只把
        规范化后的地址显示回输入框（协议保持用户所选）。调用前已核对探测绑定。
        """
        base_url = str(getattr(result, "base_url", "") or "")
        protocol = str(getattr(result, "protocol", "") or "")
        ok = bool(getattr(result, "ok", False))
        if base_url and base_url != self.base_url_edit.text().strip():
            self.base_url_edit.setText(base_url)
        if not ok:
            return
        if protocol:
            index = self.protocol_combo.findData(protocol)
            if index >= 0 and index != self.protocol_combo.currentIndex():
                blocked = self.protocol_combo.blockSignals(True)
                try:
                    self.protocol_combo.setCurrentIndex(index)
                finally:
                    self.protocol_combo.blockSignals(blocked)
                self._sync_auth_choices()
                self._sync_protocol_row()
        draft = self._draft(PAGE_MODELS)
        document = dict(draft.document)
        connections = [dict(row) for row in (document.get("connections") or [])]
        position = next((i for i, row in enumerate(connections)
                         if row.get("connectionId") == self._connection_id), -1)
        if position < 0:
            return
        row = connections[position]
        if base_url and str(row.get("baseUrl") or "") != base_url:
            row["baseUrl"] = base_url
        if protocol and str(row.get("protocol") or "") != protocol:
            row["protocol"] = protocol
        connections[position] = row
        document["connections"] = connections
        draft.document = document

    def _probe_finished(self, thread=None):
        """只收口发出该 `finished` 的线程自己；过期线程只收线程对象，不碰当前新探测的 UI/绑定。

        非阻塞 `wait(0)` 返回 True 确认 OS 线程已退出后才摘 `_LIVE_PROBES` 强引用并
        `deleteLater`；未退出时不摘表、不删除、不清窗口引用，用弱引用单次 timer 稍后
        重试（不在 GUI 线程 `wait(2000)` 长等，避免高负载下卡住事件泵）。
        """
        if thread is None:
            sender_t = None
            try:
                sender_t = self.sender()
            except Exception:  # noqa: BLE001 - 直接调用时 sender() 可能不可用
                pass
            thread = sender_t if isinstance(sender_t, QThread) else self._probe_thread
        is_current = thread is not None and thread is self._probe_thread
        if thread is not None and shiboken6.isValid(thread):
            if not thread.wait(0):
                if shiboken6.isValid(self):
                    wref = weakref.ref(self)
                    tref = weakref.ref(thread)

                    def _retry(w=wref, t=tref):
                        wo, to = w(), t()
                        if wo is not None and to is not None and shiboken6.isValid(wo):
                            wo._probe_finished(to)

                    QTimer.singleShot(100, self, _retry)
                return
            _LIVE_PROBES.discard(thread)
            thread.deleteLater()
        if not is_current or not shiboken6.isValid(self):
            return
        self._probe_thread = None
        self._probe_binding = None
        self.test_button.setText(settings_copy.MODEL_TEST_ACTION)
        self.test_button.setEnabled(True)
        self.model_list.set_busy(False)
        self._probe_closing = False

    def done(self, result):
        # 关窗只负责取消探测并立即放行，不在 GUI 线程等网络收尾；线程由 `_LIVE_PROBES`
        # 持有到 `wait()` 确认退出后销毁，窗口先析构也带不走活 QThread。
        if self._probe_thread is not None:
            self._probe_closing = True
            self._probe_binding = None
            self._probe_thread.cancelled.set()
        super().done(result)

    def closeEvent(self, event):
        if self._probe_thread is not None:
            self._probe_closing = True
            self._probe_binding = None
            self._probe_thread.cancelled.set()
        super().closeEvent(event)

    # -------------------------------------------------------- 对话偏好
    def _build_execution_page(self) -> None:
        """「对话偏好」页（设置页重构 B2）：整页由 `execution_page.ExecutionPage` 建。

        这一页**没有保存按钮**（规格 §1.0 第 4 条）：三组五行各自改完即写，回执走宿主的
        `SaveNotice`——本窗只把页面那枚 `saved` 转发到自己的 `saved` 上，那条回执线
        （`saved → settings_host.save_notice`）一行都不用新接。
        """
        body, form = self._page(PAGE_EXECUTION)
        self.execution_page = execution_page.ExecutionPage(self._config, body)
        form.addWidget(self.execution_page)
        # 宿主与 `problem_notice` 按这个名字读"联网搜索那一节"（换页重读、自动开启后刷新）
        self.web_search = self.execution_page.web_search
        self.execution_page.saved.connect(self.saved)

    def attach_preferences(self, drawer) -> None:
        """抽屉那两行（关窗行为 / 人设）自 B2 起**不再搬进这一页**。

        本页自己造控件、自己即时写盘（`pet/assistant/execution_page.py`），抽屉里那一对
        是旧的草稿控件，一个页面都不再使用它们。它们仍是抽屉的子控件（抽屉本体到 B3 才
        拆），留着不藏就是两块浮在「高级」页左上角的孤儿行——所以这条缝的职责现在只剩
        "把它们收起来"。签名保留：`ai_settings_entry.assemble()` 那条路一行都不用改。
        """
        for name in ("keep_running_row", "persona_row"):
            row = getattr(drawer, name, None)
            if row is not None:
                row.hide()

    def _render_execution(self) -> None:
        """按配置重读这一页（进页 / 保存后）。工作区由顶栏选择器接管，页上没有第二个编辑器。"""
        page = getattr(self, "execution_page", None)
        if page is not None:
            page.refresh()

    def _refresh_execution_draft(self) -> None:
        """读一次执行文档（后台；失败保留原草稿并记录，不阻塞 GUI）。"""
        client = self._client
        generation = self._load_generation

        def work():
            return client.load(PAGE_EXECUTION)

        self._dispatch("execution_load", work, meta=(generation,))

    def _on_execution_load_done(self, meta: tuple, result, error) -> None:
        generation = int(meta[0]) if meta else 0
        if generation != self._load_generation:
            return
        if error is not None:
            log.warning("设置保存后读不到工作目录：%s", human_error.detail(error))
            return
        if isinstance(result, Draft):
            self._drafts[PAGE_EXECUTION] = result

    # ------------------------------------------------------------------ 保存
    def _on_save(self, namespace: str, *, workspace_only: bool = False) -> None:
        """这一页唯一还需要用户按一次的东西：**把密钥交给系统**。

        2026-11-25 拆开（R3）：这个函数原来同时干"写密钥"和"写文档"两件事，于是文档那一半
        被绑在按钮上。现在它只是按需调用两个内部方法——`_persist_key`（显式动作）与
        `_persist_document`（每一次改动自己走，页脚按钮也复用它，不复制 CAS 逻辑）。
        非模型页（对话偏好页的工作区身份）仍是原来的那条一次写入，见 `_persist_workspace`。
        """
        if namespace == PAGE_MODELS:
            if self._persist_key():
                # 密钥写进去了 → 把 `credentialRef` 也写进文档（否则下一次启动找不到它）。
                self._persist_document()
            return
        self._persist_workspace(namespace, workspace_only=workspace_only)

    def _show_write_failure(self, message: str, *, conn_id: str | None = None) -> None:
        self._pending_status_text = ""
        notice = getattr(getattr(self, "_settings_owner", None), "save_notice", None)
        if notice is not None and notice.text():
            notice.clear()
        effective_cid = self._connection_id if conn_id is None else conn_id
        self._set_model_status(message, tone="fail", conn_id=effective_cid)

    def _persist_key(self) -> bool:
        """把这一格里的密钥写进系统凭据；`False` = 该停在这里，一个字节都不许写盘。

        钥匙串写失败时**不回退**到明文配置（规格的硬约束），所以返回 False 时调用方连文档
        都不写：写到一半的配置会让下一轮启动拿一个指向不存在凭据的 `credentialRef`。
        """
        key = self.api_key_edit.text().strip()
        if not key:
            return True
        from ..chat.models import SecretStore

        import uuid

        reference = f"provider/assistant/{uuid.uuid4().hex}"
        if not SecretStore().set(reference, key):
            self._show_write_failure(settings_copy.MODEL_KEY_SAVE_FAILED)
            return False
        self._credential_ref = reference
        # 写进去就清空输入框：那一格与页脚那枚按钮说的都是"还没交出去的密钥"，
        # 交出去了它们就该一起消失（`_sync_unsaved` 按这一格的内容判显隐）。
        self.api_key_edit.clear()
        self._sync_key_status()
        return True

    def _persist_document(self, reason: str = "", *, force: bool = False) -> int | None:
        """把这一页的草稿**立刻**写成一份完整快照交给存活控制器。

        串行排队由控制器负责：同一份文档不会并发压在同一个 `expectedRevision` 上，
        窗口销毁后队列里的下一笔仍然会写。读盘未回来时先记下「有待写」与最后一次
        原因，回执落地、本地改动合并到新基线之后再提交。
        """
        self._note_local_edit()
        if self._load_pending:
            self._deferred_write = True
            self._deferred_reason = reason
            self._deferred_force = bool(force or self._deferred_force)
            self._sync_pending_write(reason, force)
            return None
        self._writer.clear_pending(self)
        draft = self._draft(PAGE_MODELS)
        previous_model = self._in_use_model_id()
        document = self._compose(PAGE_MODELS, draft.document)
        draft.document = document
        self._refresh_client()
        ticket = self._writer.enqueue(
            document, reason=reason, previous_model=previous_model,
            client=self._client, owner=self, config=self._config,
            force=bool(force or self._conflict is not None),
        )
        if ticket is None:
            return None
        self._write_conn_by_ticket[ticket] = str(self._connection_id or "")
        if self._probe_pending_context is None:
            self._set_pending_status(_SAVING_TEXT, conn_id=self._connection_id)
        self._pending_save_text_by_ticket[ticket] = self._pending_status_text or _SAVING_TEXT
        return ticket

    def _on_writer_settled(self, item, result, error, has_more: bool = False) -> None:
        """存活控制器写完一笔：簿记照常更新；`self.status` 只在来源连接仍为当前浏览连接时写。"""
        ticket = item.ticket
        source_cid = self._write_conn_by_ticket.pop(ticket, str(self._connection_id or ""))
        self._clear_settled_pending_for_ticket(ticket, source_cid)
        is_current = source_cid == self._connection_id
        reason = item.reason
        previous_model = item.previous_model
        sent_document = item.document
        context = self._probe_pending_context
        probe_owned_elsewhere = (context is not None
                                 and context.get("ticket") != ticket)
        if error is not None:
            message = (str(error) if isinstance(error, AiSettingsError)
                       else human_error.for_config(
                           error, hint="改一下再试一次", saving=True))
            if is_current:
                self._show_write_failure(message, conn_id=source_cid)
                self._finish_probe_write_context("failed", message, ticket=ticket, write_ui=True)
            else:
                # 迟到失败只清探测上下文簿记，绝不把 A 的错误写到 B 的反馈条上
                self._finish_probe_write_context("failed", message, ticket=ticket, write_ui=False)
            return
        if result is None or not isinstance(result, SaveResult):
            message = human_error.for_config(
                RuntimeError("后台保存设置没有返回结果"),
                hint="改一下再试一次", saving=True)
            if is_current:
                self._show_write_failure(message, conn_id=source_cid)
                self._finish_probe_write_context("failed", message, ticket=ticket, write_ui=True)
            else:
                self._finish_probe_write_context("failed", message, ticket=ticket, write_ui=False)
            return
        save_result = result
        if save_result.committed:
            draft = self._draft(PAGE_MODELS)
            if draft.document == sent_document:
                draft.document = dict(save_result.document)
            draft.revision = int(save_result.revision)
            draft.mutation_id = ""
            self._persisted[PAGE_MODELS] = dict(save_result.document)
            # 回执落盘才结清编辑器账本里已进这份文档的草稿；保存途中新写的草稿由
            # `clear_commits` 按值比对留下，避免旧 `edits` / `_CLEARED` 在下次获取模型时重放。
            self.model_facts.clear_commits(save_result.document)
            self._sync_facts_meta()
            if probe_owned_elsewhere:
                if has_more:
                    return
            self._forget_conflict()
            if self.model_list.in_use != self._in_use_model_id():
                self._sync_model_list()
            else:
                self._sync_connection_overview()
            self._sync_provider_rail()
            if is_current:
                switched = _model_switched_note(save_result.document, previous_model)
                self._set_model_status(
                    _commit_text(save_result, reason=reason, extra="" if reason else switched),
                    tone="ok", conn_id=source_cid)
                self._finish_probe_write_context("committed", ticket=ticket, write_ui=True)
            else:
                self._finish_probe_write_context("committed", ticket=ticket, write_ui=False)
            self.models_saved.emit()
            self.saved.emit()
            return
        # 冲突：草稿与冲突簿记照常更新；只有来源连接仍是当前浏览连接时才落屏与显示 rebase。
        self._conflict = save_result
        self._conflict_conn_id = source_cid
        draft = self._draft(PAGE_MODELS)
        conn_row = next((r for r in (draft.document.get("connections") or ())
                         if str(r.get("connectionId") or "") == source_cid), None)
        conn_label = provider_flow.provider_short_name(conn_row) if conn_row else (source_cid or "当前连接")
        message = _conflict_text(save_result)
        self._conflict_message = f"连接「{conn_label}」：{message}"
        if is_current:
            # 保持主树顺序：先写失败状态（内部会清掉顶部旧 SaveNotice），再让探测上下文拼接读列表回执。
            self._show_write_failure(self._conflict_message, conn_id=source_cid)
            self._finish_probe_write_context("failed", self._conflict_message, ticket=ticket, write_ui=True)
            self._status_conn_id = source_cid
            self._conflict_display_text = self.status.text()
            self._conflict_tone = str(self.status.property("tone") or "fail")
        else:
            # 非当前连接：只离线算出与拼接规则一致的恢复文本并缓存，绝不先写再清空（那会抹掉 B 自己的提示）。
            ctx = self._probe_pending_context
            if (ctx and ctx.get("ticket") == ticket
                    and ctx.get("connection_id") in (None, source_cid)):
                self._conflict_display_text = f"{ctx['read']}\n{self._conflict_message}"
                self._conflict_tone = "warn"
            else:
                self._conflict_display_text = self._conflict_message
                self._conflict_tone = "fail"
            self._finish_probe_write_context(
                "failed", self._conflict_message, ticket=ticket, write_ui=False)
        self._sync_status_ownership(restore=False)

    def _refresh_client(self) -> None:
        """写盘前先看一眼那条连接还能不能用（离线后重启：配置服务换了进程）。

        `HarnessConfigLink` 保留同一对象（写盘队列与鱼群页共用它），但按真实 client/连接
        代次刷新内部缓存；已入队写继续走这份链接（关窗租约持有的连接不会被丢弃）。其余
        旧连接照旧按 connection_for 换新。
        """
        owner = getattr(self, "_settings_owner", None)
        if owner is None:
            return
        from .ai_settings_entry import UnavailableLink, connection_for
        from .harness_config import HarnessConfigLink

        current = getattr(self._client, "connection", None)
        if isinstance(current, HarnessConfigLink):
            current.refresh()
            return
        try:
            candidate = connection_for(owner)
        except Exception:  # noqa: BLE001 - 换不到就用原 client 试一次
            return
        if isinstance(candidate, UnavailableLink) and current is not None                 and not isinstance(current, UnavailableLink):
            return
        self._client = AiSettingsClient(candidate, config=self._config)

    def _persist_workspace(self, namespace: str, *, workspace_only: bool = False) -> None:
        """对话偏好页那一次写入（工作区身份由顶栏选择器提交，本窗只是执行者）。

        `config.patch` 走后台线程；同一份执行文档仍串行（前一笔回执落地前下一笔只排队）。
        """
        self._workspace_queued = (namespace, bool(workspace_only))
        if self._workspace_writing or self._load_pending:
            return
        self._start_next_workspace_write()

    def _start_next_workspace_write(self) -> None:
        if self._workspace_writing or self._workspace_queued is None or self._load_pending:
            return
        namespace, workspace_only = self._workspace_queued
        self._workspace_queued = None
        self._workspace_writing = True
        self._write_workspace(namespace, workspace_only=workspace_only)

    def _finish_workspace_write(self) -> None:
        self._workspace_writing = False
        self._workspace_inflight = None
        if self._workspace_queued is not None and not self._load_pending:
            self._start_next_workspace_write()

    def _write_workspace(self, namespace: str, *, workspace_only: bool = False) -> None:
        draft = self._draft(namespace)
        previous_id = _workspace_id_of(draft.document)
        try:
            self._refresh_client()
            draft.document = self._compose(namespace, draft.document)
        except AiSettingsError as exc:
            self._set_model_status(str(exc))
            self._finish_workspace_write()
            return
        except Exception as exc:  # noqa: BLE001 - 传输失败要说出来
            self._set_model_status(human_error.for_config(
                exc, hint="改一下再试一次", saving=True))
            self._finish_workspace_write()
            return
        client = self._client
        mutation_id = draft.ensure_mutation_id()
        sent_document = copy.deepcopy(draft.document)
        worker_draft = Draft(
            namespace=namespace,
            document=copy.deepcopy(draft.document),
            revision=int(draft.revision),
            mutation_id=mutation_id,
        )
        epoch = self._draft_epoch

        def work():
            return client.save_with_receipt_retry(worker_draft, attempts=2)

        self._set_pending_status(_SAVING_TEXT)
        job_id = self._dispatch(
            "workspace", work,
            meta=(epoch, namespace, bool(workspace_only), previous_id, sent_document))
        self._workspace_inflight = {
            "job_id": job_id,
            "sent_document": sent_document,
        }

    def _on_workspace_done(self, meta: tuple, result, error) -> None:
        epoch = int(meta[0]) if meta else 0
        namespace = str(meta[1]) if len(meta) > 1 else PAGE_EXECUTION
        workspace_only = bool(meta[2]) if len(meta) > 2 else False
        previous_id = str(meta[3]) if len(meta) > 3 else ""
        epoch_current = epoch == self._draft_epoch
        try:
            if error is not None:
                if epoch_current:
                    if isinstance(error, AiSettingsError):
                        self._set_model_status(str(error))
                    else:
                        self._set_model_status(human_error.for_config(
                            error, hint="改一下再试一次", saving=True))
                    self._pending_status_text = ""
                return
            if result is None:
                if epoch_current:
                    self._set_model_status(human_error.for_config(
                        RuntimeError("后台保存设置没有返回结果"),
                        hint="改一下再试一次", saving=True))
                    self._pending_status_text = ""
                return
            save_result = result
            if not isinstance(save_result, SaveResult):
                if epoch_current:
                    self._set_model_status(human_error.for_config(
                        RuntimeError("后台保存设置没有返回结果"),
                        hint="改一下再试一次", saving=True))
                    self._pending_status_text = ""
                return
            if not epoch_current:
                log.info("执行偏好写盘回执已过期（代次 %s != %s），丢弃 UI 更新",
                         epoch, self._draft_epoch)
                return
            if save_result.committed:
                draft = self._draft(namespace)
                sent_document = (self._workspace_inflight or {}).get("sent_document")
                if sent_document is None or draft.document == sent_document:
                    draft.document = dict(save_result.document)
                draft.revision = int(save_result.revision)
                draft.mutation_id = ""
                moved = _workspace_moved_note(previous_id, _workspace_id_of(draft.document))
                self._persisted[namespace] = dict(save_result.document)
                self._pending_status_text = ""
                self._set_model_status(_commit_text(save_result, extra=moved), tone="ok")
                self._forget_conflict()
                if workspace_only:
                    self._render_execution()
                else:
                    self.reload()
                self.saved.emit()
                return
            self._pending_status_text = ""
            self._set_model_status(_conflict_text(save_result), tone="fail")
        finally:
            self._finish_workspace_write()

    def _forget_conflict(self) -> None:
        self._conflict = None
        self._conflict_conn_id = ""
        self._conflict_message = ""
        self._conflict_display_text = ""
        self._conflict_tone = "fail"
        self.rebase_button.hide()
        self._sync_model_footer_visibility()

    def _sync_status_ownership(self, *, restore: bool = True) -> None:
        """状态与冲突条只挂在来源连接的详情下：别的连接不代显也不代操作。"""
        cid = self._connection_id
        if self._conflict is not None and self._conflict_conn_id == cid:
            if restore and (self._conflict_display_text or self._conflict_message):
                self._set_model_status(
                    self._conflict_display_text or self._conflict_message,
                    tone=self._conflict_tone, conn_id=cid)
            self.rebase_button.show()
        else:
            self.rebase_button.hide()
            if self.status.text() and self._status_conn_id and self._status_conn_id != cid:
                self._set_model_status("", "", conn_id="")
        self._sync_model_footer_visibility()

    def _on_rebase_and_save(self) -> None:
        """「以我的为准再存」：把草稿的基线挪到胜出的 revision，再提交一次。

        `rebase_after_conflict` 会换一个新的 mutationId——内容没变、基线变了，这是一个
        新请求，不是重试（重试用同一个 id，那是"回执丢了"的语义）。
        """
        result = self._conflict
        if result is None:
            return
        draft = self._draft(PAGE_MODELS)
        try:
            self._client.rebase_after_conflict(draft, result)
        except ValueError as exc:              # 已经是提交状态：没有冲突可挪
            log.info("这次保存不需要以我为准：%s", exc)
            self._forget_conflict()
            return
        self._forget_conflict()
        self._writer.rebase(result.current_document, result.current_revision)
        # 内容与草稿一致（这是同一次改动的第二次提交），所以绕开"没变就不写"那条判据。
        self._persist_document(force=True)

    def _compose(self, namespace: str, current: dict[str, Any]) -> dict[str, Any]:
        document = dict(current)
        if namespace == PAGE_MODELS:
            document = self._capture_current_connection()
            document["assistantModelRef"] = self._composed_reference(document)
            return document
        # 工作区由顶栏选择器通过 workspace_menu.save_workspace 提交；偏好页不拼第二份补丁。
        return document

    def _composed_reference(self, document: Mapping[str, Any]) -> dict:
        """保存时那一份 `assistantModelRef`：**不替用户换默认模型**。

        旧实现在每次保存时把它写成"当前编辑的连接 + 当前下拉的模型"，于是改一下 B 连接
        的地址就把顶栏的模型搬到了 B——那不是用户说过的任何一句话。现在的规则只有两条：

        1. 默认模型指向的连接**就是**正在编辑的这条：模型仍在这条连接的清单里就保留，
           否则回落到第一个（模型被删掉了，指向一个不存在的名字只会让下一轮发不出去）；
        2. 没有可用的默认模型（首次接入）时：落到正在编辑的这条连接的第一个模型。

        其余情况原样返回——别的连接那一格不经过这张表单，一个字节都不碰。
        """
        reference = dict(document.get("assistantModelRef") or {})
        connection_id = self._connection_id or "conn:default"
        models = [str(row.get("id") or "")
                  for row in (self._current_connection(document).get("models") or [])]
        target = str(reference.get("connectionId") or "")
        if target == connection_id:
            model_id = str(reference.get("modelId") or "")
            if model_id not in models:
                model_id = models[0] if models else ""
            if not model_id:
                return reference
            return {"connectionId": connection_id, "modelId": model_id,
                    "protocol": self._selected_protocol()}
        if self._reference_is_valid(document, reference):
            return reference
        if models:
            return {"connectionId": connection_id, "modelId": models[0],
                    "protocol": self._selected_protocol()}
        return reference

    @staticmethod
    def _reference_is_valid(document: Mapping[str, Any], reference: Mapping[str, Any]) -> bool:
        """那一对 (connectionId, modelId) 在文档里是否真的存在（不存在就不算"有默认模型"）。"""
        connection_id = str(reference.get("connectionId") or "")
        model_id = str(reference.get("modelId") or "")
        if not connection_id or not model_id:
            return False
        for row in document.get("connections") or []:
            if row.get("connectionId") != connection_id:
                continue
            return any(str(entry.get("id") or "") == model_id for entry in row.get("models") or [])
        return False
