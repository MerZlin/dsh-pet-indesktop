# -*- coding: utf-8 -*-
"""右键菜单 / 设置页「Agent 联动 → DSH 外部对话」弹窗（D4.5-B2/A10 的产品入口）。

它解决的问题
============
v2 通道此前只有 `scripts/dsh_channel_probe.py` 一个 CLI 入口——用户没有地方**开**
它、也看不到它为什么没起来。这个弹窗补上三件事，别的一概不做：

1. **明确的启用/停用**：按 profile 逐个开、逐个关。**默认全关**，装桥接插件不等于
   开通道（插件只在看到某个 profile 的启用文件时才监听）。
2. **每 profile 的状态与失败原因**：已启用/已关闭、端口、可用性，以及失败原因
   （端口被占、dsh 没在跑、插件没重启…）都用产品人话说完，不显示内部码。
3. **只读外部投影**：订阅外部 DSH 的事件流，按 ``dsh-external`` 命名空间展示；
   **只在弹窗打开期间订阅**，关窗即收（没有后台常驻、不落盘、不进本地会话库）。

四条边界（与后端同源，不在 UI 层重写一遍）
=========================================
- 不替换旧状态桥：这里不读也不写 ``dsh-{pid}.jsonl``，关掉弹窗对桌宠动画零影响。
- 不写本地权威：投影只读展示；外部审批在外部 DSH 上点，本地权限决定一位不动。
- 外部不可用时本地照常：拿不到端点就只显示原因，不弹错、不重试刷、不影响其它功能。
- 不做新聊天拓扑：没有输入框，这个弹窗不发提示词（发话仍由外部 DSH 自己的界面承担）。

视觉沿用 ``pet/network_info_dialog.py`` 的既有令牌（卡片 12px 圆角、13px 正文 /
12px 提示、强调色 #0a84ff、跟随明暗），不发明新语言。
"""
from __future__ import annotations

import logging
import threading

import shiboken6
from PySide6.QtCore import QTimer
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from . import dsh_channel

logger = logging.getLogger(__name__)

#: 「结局落点」（`ResultPort` + `deliver`）的实现住在 `pet/assistant/offthread.py`，
#: 本模块**不复制**第二份。但它是助手包里的模块，而 no-chat 变体
#: （`--exclude-module pet.assistant`）整包不带：模块层 import 会让设置进程一进来就
#: `ModuleNotFoundError`（2026-12-11 打包冒烟：`--settings` 直接崩，traceback 落在
#: 本文件第 46 行）。所以只在**用到时**取，取不到就走下面那条既有降级路径。
_ASSISTANT_PACKAGE = "pet.assistant"


def _offthread():
    """→ `pet.assistant.offthread`，或 None（本变体不含助手）。**只在 GUI 线程调用**。

    只吞「这个变体没有助手」这一件事：模块名必须**精确**等于 `pet.assistant`。
    `pet.assistant` 在而 `offthread` 不在（改名 / 拆分 / 内部导入失败）是真缺陷，
    必须原样抛出去——把它当成变体差异吞掉，就变成静默少一个功能。
    """
    try:
        from ..assistant import offthread
    except ModuleNotFoundError as exc:
        if str(getattr(exc, "name", "") or "") != _ASSISTANT_PACKAGE:
            raise
        return None
    return offthread

#: 投影区最多显示多少条（有界：弹窗开着放一天也不会涨）。
_VIEW_LIMIT = 200
#: 界面刷新节拍：投影是内存里的有界表，刷新只是重画，0.4 s 足够跟手又不抖。
_REFRESH_MS = 400
#: 订阅失败后的重试间隔（只在弹窗打开期间；鉴权/不可用直接停，不刷）。
_RETRY_S = 3.0


def _stylesheet(widget: QWidget) -> str:
    """令牌与「网络信息」弹窗同一套（随明暗主题切换）。"""
    dark = widget.palette().color(QPalette.ColorRole.Window).lightness() < 128
    if dark:
        window, card, border = "#202024", "#2a2a30", "#3a3a42"
        text, hint = "#e0e0e6", "#9a9aa3"
    else:
        window, card, border = "#fcfcfd", "#ffffff", "#e2e4e8"
        text, hint = "#252525", "#777777"
    accent = "#0a84ff"
    return f"""
    QDialog, QWidget#dshChannelBody {{
        background: {window};
        color: {text};
        font-size: 13px;
    }}
    QLabel#dshChannelTitle {{
        font-size: 15px;
        font-weight: 600;
        color: {text};
        background: transparent;
    }}
    QLabel[role="label"] {{
        color: {hint};
        font-size: 12px;
    }}
    QLabel[role="value"] {{
        color: {text};
        font-size: 13px;
    }}
    QLabel#dshChannelHint {{
        color: {hint};
        font-size: 12px;
    }}
    QFrame#dshChannelCard {{
        background: {card};
        border: 1px solid {border};
        border-radius: 12px;
    }}
    QPushButton {{
        background: {card};
        border: 1px solid {border};
        border-radius: 7px;
        padding: 5px 12px;
        color: {text};
    }}
    QPushButton[accent="true"] {{
        border-color: {accent};
        color: {accent};
    }}
    QPushButton:disabled {{
        color: {hint};
        border-color: {border};
    }}
    QPlainTextEdit#dshChannelTranscript {{
        background: {card};
        border: 1px solid {border};
        border-radius: 7px;
        color: {text};
        font-size: 12px;
    }}
    """


# ------------------------------------------------------------------ 纯函数（可单测）
def state_text(status: dsh_channel.ChannelStatus) -> str:
    """一条 profile 的状态行（用户能读的那一版，不出现内部码）。"""
    if not status.available:
        if not status.enabled:
            return "未启用"
        return f"已启用但连不上 · {status.detail or '外部 DSH 现在不可用'}"
    return f"已启用 · 端口 {status.port}"


def frame_line(item: dict) -> str:
    """投影里的一条 → 一行文本（只读展示，不发话）。"""
    kind = str(item.get("kind") or "")
    text = str(item.get("text") or "").strip().replace("\n", " ")
    labels = {
        "user": "你（外部）",
        "assistant": "DSH",
        "tool-call": "工具调用",
        "tool-result": "工具结果",
        "turn-start": "回合开始",
        "turn-end": "回合结束",
        "approval-request": "等你审批",
        "approval-resolved": "审批已处理",
        "idle": "空闲",
        "lane": "会话",
        "error": "出错",
    }
    label = labels.get(kind, kind or "记录")
    if kind == "tool-call":
        detail = str(item.get("tool") or "")
        args = str(item.get("args") or "")[:160]
        text = f"{detail} {args}".strip() or text
    if kind == "turn-end":
        text = str(item.get("reason") or "")
    if len(text) > 300:
        text = text[:300] + "…"
    return f"{label}：{text}" if text else label


# ------------------------------------------------------------------ 订阅线程
#: 投递载荷的三种结局：状态、一帧投影、客户端本身（GUI 侧回填/关窗要用它）。
KIND_STATE = "state"
KIND_FRAME = "frame"
KIND_CLIENT = "client"


def _poster(offthread, port):
    """GUI 线程：把「落点 + 记号句柄」绑成 worker 侧唯一的投递口 ``post(payload, what=)``。

    这样线程帧里仍然是**一个纯函数**（无绑定属主、无 QObject），而 ``offthread`` 这个模块
    只在 GUI 线程被摸一次——worker 自己一次 import 都不做(`pet/assistant/heavy_imports.py`
    记的那族崩溃就是"导入发生在快线程"导致的)。

    本变体不含助手（`_offthread()` → None）时返回 None：落点根本不存在，投递口也就没有，
    订阅线程不会起（见 :meth:`DshChannelDialog._maybe_start_stream`）。
    """
    if offthread is None or port is None:
        return None

    def post(payload, *, what: str) -> bool:
        return offthread.deliver(port, payload, what=what)

    return post


def _post(post, kind: str, value, what: str) -> bool:
    """worker：把一种结局投回 GUI 线程（载荷只有纯数据）；投不出去就说明没人听了。

    ``post`` 是 :func:`_poster` 建好的投递口；本变体不含助手时它是 None——第一次投递就
    返回 False，订阅线程按既有语义「接收方没了」收线（不会去 import 任何东西）。
    """
    if post is None:
        logger.info("%s：本变体不含助手组件，没有投递落点，结果丢弃", what)
        return False
    return post((kind, value), what=what)


def _stream_offthread(profile, client_factory, stop, post) -> None:
    """worker：订阅一个 profile 的事件流，把状态 / 帧 / 客户端三样投回 GUI 线程。

    线程帧里只有 profile（从配置文件派生的纯数据）、工厂、一个 `Event` 和一个投递口——
    **弹窗一个字节都不进线程**。旧形状是 `Thread(target=self._stream_worker)`：弹窗在订阅
    在飞时被拆掉，Python 壳仍挂在 worker 帧上，最后一次释放（C++ 析构）就落在非 GUI 线程
    （`pet/qt_delivery.py` 记的那族 `0xC0000005` / `0xC0000374`）。

    「投不出去」是终态：接收方没了，再订阅下去只是空转，所以直接收线。
    """
    client = None
    try:
        client = client_factory(profile, timeout=4.0)
        # 客户端自己不是 QObject（`dsh_channel.DshChannelClient` 是纯 Python），
        # 随载荷过线程是安全的；GUI 侧的回填与关窗收线都要它。
        if not _post(post, KIND_CLIENT, client, "外部对话客户端"):
            return
        if not _post(post, KIND_STATE, "connected", "外部对话状态"):
            return
        for frame in client.events(stop, idle_sleep=0.5):
            if stop.is_set():
                return
            if frame.get("kind") == "connection":
                if not frame.get("ok"):
                    reason = str(frame.get("reason") or "disconnected")
                    if not _post(post, KIND_STATE, reason, "外部对话状态"):
                        return
                    if reason in ("auth", "not_running", "protocol"):
                        return
                continue
            if not _post(post, KIND_FRAME, frame, "外部对话帧"):
                return
    except dsh_channel.ChannelError as exc:
        _post(post, KIND_STATE, exc.reason, "外部对话状态")
    except Exception:  # noqa: BLE001 - 后台异常只影响这个视图
        logger.debug("外部对话：订阅中断", exc_info=True)
        _post(post, KIND_STATE, "network", "外部对话状态")
    finally:
        if client is not None:
            try:
                client.close_active()
            except Exception:  # noqa: BLE001
                pass


class DshChannelDialog(QDialog):
    """外部对话弹窗：启用/停用 + 每 profile 状态 + 只读投影。

    ``profiles`` 可注入（测试用；缺省取真实 profile 列表）。**打开它不会启用任何
    profile**——启用只发生在用户点「启用」时。
    """

    def __init__(self, parent: QWidget | None = None, *, profiles=None,
                 client_factory=None) -> None:
        super().__init__(parent)
        self._profiles_provider = profiles
        self._client_factory = client_factory or dsh_channel.DshChannelClient
        #: 订阅结局的落点：worker 只拿它的记号句柄（强引用在 GUI 侧登记表），
        #: 弹窗被拆掉时那一投由 `offthread.deliver` 记一句再丢。
        #: no-chat 变体没有 `pet.assistant`（`_offthread()` → None）：落点与投递口都不
        #: 存在，于是不订阅、没有实时投影——窗口本身照常可用（profile、启用/停用、
        #: 状态刷新都不依赖助手）。这是既有语义里「投不出去就是终态」那条的静态版。
        offthread = _offthread()
        self._port = None if offthread is None else offthread.ResultPort(self)
        if self._port is not None:
            self._port.posted.connect(self._on_posted)
        #: worker 侧唯一的投递口（本变体没有助手时是 None，见 `_poster`）。
        self._post = _poster(offthread, None if self._port is None else self._port.port())
        self._projection = dsh_channel.DshProjection(capacity=_VIEW_LIMIT)
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None
        self._client = None
        self._streaming_profile: str = ""
        self._rendered = 0
        self._status_cache: dict[str, dsh_channel.ChannelStatus] = {}

        self.setWindowTitle("DSH 外部对话")
        self.setObjectName("dshChannelDialog")
        self.setMinimumWidth(460)
        self.setMinimumHeight(420)
        self.setStyleSheet(_stylesheet(self))
        self._build_ui()
        self._refresh_status()

        self._timer = QTimer(self)
        self._timer.setInterval(_REFRESH_MS)
        self._timer.timeout.connect(self._render_projection)
        self._timer.start()

    # ------------------------------------------------------------ 构建
    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        title = QLabel("DSH 外部对话", self)
        title.setObjectName("dshChannelTitle")
        layout.addWidget(title)

        self.description = QLabel(
            "让外部 DeepSeek Harness 把对话接到桌宠看。"
            "默认不开；不开的时候桌宠照常工作，状态联动也不受影响。"
            "开了之后只有你能看到，桌面不会多出输入框——发话仍然在 DSH 里。",
            self,)
        self.description.setObjectName("dshChannelHint")
        self.description.setWordWrap(True)
        layout.addWidget(self.description)

        self.card = QFrame(self)
        self.card.setObjectName("dshChannelCard")
        self.card_layout = QVBoxLayout(self.card)
        self.card_layout.setContentsMargins(14, 12, 14, 12)
        self.card_layout.setSpacing(8)
        layout.addWidget(self.card)

        self.hint_label = QLabel("", self)
        self.hint_label.setObjectName("dshChannelHint")
        self.hint_label.setWordWrap(True)
        layout.addWidget(self.hint_label)

        self.transcript_label = QLabel("外部对话（只读，只在打开这个窗口时读取）", self)
        self.transcript_label.setProperty("role", "label")
        layout.addWidget(self.transcript_label)
        self.transcript = QPlainTextEdit(self)
        self.transcript.setObjectName("dshChannelTranscript")
        self.transcript.setReadOnly(True)
        self.transcript.setMaximumBlockCount(_VIEW_LIMIT)
        self.transcript.setPlaceholderText("还没有内容。外部 DSH 里跑一轮，这里会出现它的事件。")
        layout.addWidget(self.transcript, 1)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.refresh_btn = QPushButton("刷新状态", self)
        self.refresh_btn.clicked.connect(self._on_refresh_clicked)
        close_btn = QPushButton("关闭", self)
        close_btn.clicked.connect(self.close)
        buttons.addWidget(self.refresh_btn)
        buttons.addWidget(close_btn)
        layout.addLayout(buttons)

    # ------------------------------------------------------------ 数据
    def profiles(self) -> list:
        if self._profiles_provider is not None:
            return list(self._profiles_provider())
        try:
            from . import _real_profiles  # 延迟取：安装链与本弹窗用同一份 profile 口径

            return list(_real_profiles())
        except Exception:  # noqa: BLE001 - 取不到就当没有（空态如实显示）
            logger.debug("外部对话：取 profile 列表失败", exc_info=True)
            return []

    def rows(self) -> list[dict]:
        """(profile, 状态) 列表，纯读，供渲染与测试共用。"""
        out = []
        for profile in self.profiles():
            status = dsh_channel.channel_status(profile)
            self._status_cache[str(profile)] = status
            out.append({"profile": profile, "name": profile.name, "status": status})
        return out

    def _refresh_status(self, *, hint: str = "") -> None:
        """重画状态区。``hint`` 非空时用它（动作刚做完要说那件事），否则用通用那句。"""
        while self.card_layout.count():
            item = self.card_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._row_widgets = {}
        rows = self.rows()
        if not rows:
            empty = QLabel("这台机器上还没找到 DSH 的配置（先跑一次 DSH）。", self.card)
            empty.setProperty("role", "value")
            empty.setWordWrap(True)
            self.card_layout.addWidget(empty)
            self.hint_label.setText("")
            self._maybe_start_stream()
            return

        for row in rows:
            self.card_layout.addWidget(self._profile_row(row))

        if hint:
            self.hint_label.setText(hint)
            self._maybe_start_stream()
            return
        enabled = [row["name"] for row in rows if row["status"].enabled]
        if enabled:
            self.hint_label.setText(
                "已启用：" + "、".join(enabled)
                + "。停用后这个 profile 下次启动 DSH 就不再开这条通道。")
        else:
            self.hint_label.setText(
                "当前一个都没启用。启用只影响你选的那一个 DSH 配置，"
                "不会改动桌宠自己的权限设置。")
        self._maybe_start_stream()

    def _profile_row(self, row: dict) -> QWidget:
        profile = row["profile"]
        status = row["status"]
        host = QWidget(self.card)
        line = QHBoxLayout(host)
        line.setContentsMargins(0, 0, 0, 0)
        line.setSpacing(8)

        name = QLabel(f"{row['name']} · {state_text(status)}", host)
        name.setProperty("role", "value")
        name.setWordWrap(True)
        line.addWidget(name, 1)

        enable_btn = QPushButton("启用", host)
        enable_btn.setProperty("accent", True)
        enable_btn.setEnabled(not status.enabled)
        enable_btn.clicked.connect(lambda _=False, p=profile: self._on_enable(p))

        disable_btn = QPushButton("停用", host)
        disable_btn.setEnabled(bool(status.enabled))
        disable_btn.clicked.connect(lambda _=False, p=profile: self._on_disable(p))

        line.addWidget(enable_btn)
        line.addWidget(disable_btn)
        self._row_widgets[str(profile)] = (enable_btn, disable_btn, name)
        return host

    # ------------------------------------------------------------ 动作
    def _on_refresh_clicked(self) -> None:
        self._refresh_status()

    def _on_enable(self, profile) -> None:
        """启用这个 profile。**只写该 profile 自己的启用文件**，不动本地权限。"""
        try:
            config = dsh_channel.enable_channel(profile, wait_seconds=0.0)
        except dsh_channel.ChannelError as exc:
            self._refresh_status(hint=f"没能启用 {profile.name}：{_human_reason(exc)}")
            return
        self._refresh_status(hint=(
            f"{profile.name} 已启用（端口 {config.port}）。"
            "如果 DSH 现在开着，需要重启一次 DSH 才会开始监听。"))

    def _on_disable(self, profile) -> None:
        try:
            dsh_channel.disable_channel(profile)
        except dsh_channel.ChannelError as exc:
            self._refresh_status(hint=f"没能停用 {profile.name}：{_human_reason(exc)}")
            return
        if self._streaming_profile == profile.name:
            self._stop_stream()
        self._refresh_status(
            hint=f"{profile.name} 已停用，通道下次启动 DSH 时不再开。")

    # ------------------------------------------------------------ 只读投影
    def _maybe_start_stream(self) -> None:
        """有可用 profile 且还没在订阅 → 起一个；否则保持安静（不弹错）。"""
        if self._worker is not None and self._worker.is_alive():
            return
        if self._port is None:
            # 本变体不含助手组件：没有投递落点，订阅起来也无处汇报 → 不起线程，
            # 投影区停在「不可用」那一句话上（状态与启停照常可用）。
            self._apply_stream_state("no_projection")
            return
        target = None
        for row in self.rows():
            if row["status"].available:
                target = row
                break
        if target is None:
            self._apply_stream_state("idle")
            return
        profile = target["profile"]
        self._streaming_profile = str(profile.name)
        self._stop.clear()
        self._worker = threading.Thread(
            target=_stream_offthread,
            args=(profile, self._client_factory, self._stop, self._post),
            daemon=True, name="pet-dsh-channel-view")
        self._worker.start()

    def _on_posted(self, payload) -> None:
        """GUI 线程：后台订阅的一种结局到了（载荷只有纯数据）。"""
        try:
            kind, value = payload
        except (TypeError, ValueError):
            return
        if kind == KIND_CLIENT:
            self._client = value
        elif kind == KIND_FRAME:
            self._apply_frame(value)
        elif kind == KIND_STATE:
            self._apply_stream_state(str(value))

    def _apply_frame(self, frame) -> None:
        if not shiboken6.isValid(self):
            return
        self._projection.apply(frame)
        if self._projection.needs_backfill and self._client is not None:
            try:
                dsh_channel.backfill_once(self._client, self._projection)
            except dsh_channel.ChannelError:
                self._projection.needs_backfill = False

    def _apply_stream_state(self, state: str) -> None:
        if not shiboken6.isValid(self):
            return
        self._stream_state = state
        if state in ("auth", "protocol"):
            self.transcript_label.setText(
                "外部对话（只读）· 连不上这条通道了，重新点「刷新状态」试试")
        elif state == "idle":
            self.transcript_label.setText(
                "外部对话（只读）· 当前没有可用的通道（先在上面启用，再重启一次 DSH）")
        elif state == "no_projection":
            self.transcript_label.setText(
                "外部对话 · 这个版本不含肥鱼助手，实时投影不可用；"
                "启用/停用与通道状态照常")

    def _render_projection(self) -> None:
        if not shiboken6.isValid(self):
            return
        items = self._projection.items()
        if len(items) == self._rendered:
            return
        for item in items[self._rendered:len(items)]:
            self.transcript.appendPlainText(frame_line(item))
        self._rendered = len(items)

    def _stop_stream(self) -> None:
        self._stop.set()
        client = self._client
        if client is not None:
            try:
                client.close_active()
            except Exception:  # noqa: BLE001
                pass
        worker = self._worker
        if worker is not None and worker.is_alive():
            worker.join(timeout=2.0)
        self._worker = None
        self._streaming_profile = ""

    # ------------------------------------------------------------ 生命周期
    def closeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        """关窗即收：停订阅、停刷新（没有任何后台常驻）。"""
        self._timer.stop()
        self._stop_stream()
        super().closeEvent(event)

    def done(self, result: int) -> None:  # noqa: N802 - Qt 命名
        self._timer.stop()
        self._stop_stream()
        super().done(result)


def _human_reason(exc: dsh_channel.ChannelError) -> str:
    """把稳定的 reason 翻成用户读得懂的一句（不暴露内部字段名）。"""
    reasons = {
        "non_loopback_host": "只允许本机地址（这个地址不是本机）",
        "bad_port": "端口不对",
        "sandbox_override_refused": "这项设置不能由通道来改",
        "channel_not_started": "通道没能起来",
    }
    return reasons.get(exc.reason, exc.detail or "未知原因")


def open_dsh_channel_dialog(parent: QWidget | None, *, profiles=None) -> "DshChannelDialog":
    """打开（非模态）外部对话弹窗；已打开时复用同一个窗口。"""
    existing = getattr(parent, "_dsh_channel_dialog", None) if parent is not None else None
    if existing is not None and shiboken6.isValid(existing):
        existing.show()
        existing.raise_()
        existing.activateWindow()
        existing._refresh_status()
        return existing
    dialog = DshChannelDialog(parent, profiles=profiles)
    if parent is not None:
        try:
            parent._dsh_channel_dialog = dialog
        except Exception:  # noqa: BLE001 - 只读宿主/受限对象
            pass
    dialog.show()
    return dialog


def build_channel_row(dialog) -> "QFrame":
    """设置页「Agent 联动」框里的那一行（标题 + 说明 + 「打开…」按钮）。

    控件与文案都留在本模块：设置页那边只需要三行（构造 → add_group → claim），
    既有 `modern_settings_dialog.py` 的行数预算才不会为了一个功能被撑开。
    """
    from ..settings_widgets import SettingRow  # 延迟导入：本模块也供右键菜单用

    button = QPushButton("打开…", dialog)
    button.clicked.connect(lambda: open_dsh_channel_dialog(dialog))
    return SettingRow(
        "dsh_channel",
        "外部对话",
        "让外部 DeepSeek Harness 把对话接到桌宠看。默认不开，不开时桌宠一切照常；"
        "开了也只在打开这个窗口时读取，不落盘、不进本地对话记录。",
        button,
    )
