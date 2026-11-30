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

import io
import logging
import threading
import urllib.error
from typing import Any, Callable, Mapping

from PySide6.QtCore import QCoreApplication, QEventLoop, QThread, QTimer, QUrl, Qt, Signal, Slot
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest

from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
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
               probe_copy, settings_copy)
from .settings_rows import (
    PinnedFooterBar, SettingsGroup, SettingsPage, SettingsRow, settings_scroll, sync_height,
)
#: 组内发丝线只有一份实现（`settings_rows._separator`）：组 1 那四行住在组级折叠区里、
#: 不在 `group.rows` 里，线得由本页自己排——但线本身不在这里另画一种。
from .settings_rows import _separator as row_separator
from .settings_sections import ModelFactsEditor
from .settings_visual import (
    SettingsCheck, SettingsCombo, SettingsLineEdit, column,
)

log = logging.getLogger(__name__)

PAGE_TITLES = ((PAGE_MODELS, "模型与连接"), (PAGE_EXECUTION, "对话偏好"))

#: 「模型」页的三组与组内行序（规格 §1.2）。测试按它断言行序，页面按它组装——
#: 两处引用同一份常量，改顺序不会只改一半。
#:
#: 2026-11-24（用户口径「模型这一块根本看不懂」）：一屏不再摆四个下拉加一个地址框。
#: 组 1 只留**"现在用哪一家"**那一行（下拉 + 添加服务商），接入细节（常用服务商 /
#: 接口地址 / 接口格式 / 认证方式）收进这一组的折叠区——用户点组标题右边那枚箭头才展开，与
#: Kimi Code 的供应商页一致（`docs/KIMICODE-UI-REFERENCE-2026-11-21.md` §5.3）。
#: 所以 `MODEL_LAYOUT` 只列**常显**的行；折叠区里那四行由 `MODEL_DETAIL_ROWS` 点名。
#:
#: 组 3 叫「密钥与测试」，三行就是用户实际的动作顺序：填密钥 →（可选）试一次提问 →
#: 测一下到底通不通。
MODEL_LAYOUT = (
    (settings_copy.MODEL_GROUP_CONNECTION, (settings_copy.MODEL_CONNECTION_TITLE,)),
    (settings_copy.MODEL_GROUP_MODELS, (settings_copy.MODEL_MODELS_TITLE,)),
    (settings_copy.MODEL_GROUP_KEYS,
     (settings_copy.MODEL_KEY_TITLE, settings_copy.MODEL_VERIFY_TITLE,
      settings_copy.MODEL_TEST_TITLE)),
)

#: 组 1 折叠区里的四行（顺序 = 用户要填的顺序）。它们不住在 `group.rows` 里，所以单独
#: 列一份；页面按它组装折叠区，注释也按它解释——免得"页面上有一行、常量里没有"。
MODEL_DETAIL_ROWS = (
    settings_copy.MODEL_PROVIDER_TITLE,
    settings_copy.MODEL_BASE_URL_TITLE,
    settings_copy.MODEL_PROTOCOL_TITLE,
    settings_copy.MODEL_AUTH_TITLE,
)

#: 行内下拉的最大宽（与 `settings_visual.SHORT_WIDTH` 同一档：够读一档，不按最长候选撑列）
ROW_CONTROL_WIDTH = 280
#: `QWidget` 的"不封顶"：`SettingsCombo` 出厂被 `short_control()` 封在 280，
#: 连接下拉要放开（它的标题是这一页最长的数据串）
UNBOUNDED = 16777215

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
AUTH_MODE_NONE = "none"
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


def _sync_separators(rows, separators) -> None:
    """组内发丝线只画在**两个都看得见**的相邻行之间。

    「接口格式」那一行只在服务商=自定义时出现；行藏了、线还留着，就在「接口地址」与它后面
    那条线之间并排留下两条 1px——那不是"组内 N-1 条"，是画错了。

    参数是"行表 + 线表"而不是一个组：组 1 那四行住在组级折叠区里（`group.rows` 只有常显
    的那一行），组自己的线表是空的，这一页必须把折叠区里那四行自己排的线交进来。
    """
    for index, separator in enumerate(separators):
        separator.setVisible(not rows[index].isHidden() and not rows[index + 1].isHidden())


def _detail_block(rows, parent) -> tuple[QWidget, list[QWidget]]:
    """把几行码成一列（行 / 发丝线 / 行），返回容器与线表。

    组级折叠区只收一个 `detail` 控件（`SettingsGroup(detail=…)`），所以几行要先码成一个
    容器；线表一起交回去，给 `_sync_separators` 在行显隐之后用。
    """
    holder = QWidget(parent)
    holder.setObjectName("ai-settings-connection-detail")
    layout = column(holder, spacing=0)
    separators: list[QWidget] = []
    for index, row in enumerate(rows):
        if index:
            line = row_separator(holder)
            separators.append(line)
            layout.addWidget(line)
        layout.addWidget(row)
    return holder, separators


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



class _ProbeThread(QThread):
    result_ready = Signal(object)

    def __init__(self, probe, target, parent=None):
        super().__init__(parent)
        self._probe = probe
        self._target = target
        self.cancelled = threading.Event()
        # 线程自己退出时先从登记表摘掉：窗口可能比它先没（`deleteLater` / 应用退出），
        # 那种情况下 `_probe_finished` 永远等不到派发，没人替它摘。
        self.finished.connect(self._retire, Qt.ConnectionType.QueuedConnection)

    def start(self, *args, **kwargs):
        """登记之后再启动：线程一旦跑起来，窗口随时可能已经不是它的持有者。"""
        _install_exit_hook()
        _LIVE_PROBES.add(self)
        super().start(*args, **kwargs)

    def _retire(self):
        _LIVE_PROBES.discard(self)

    def run(self):
        manager = QNetworkAccessManager()

        def open_url(request, timeout):
            if self.cancelled.is_set():
                raise urllib.error.URLError("cancelled")
            outgoing = QNetworkRequest(QUrl(request.full_url))
            outgoing.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute,
                                  QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
            for name, value in request.header_items():
                outgoing.setRawHeader(name.encode(), value.encode())
            reply = manager.sendCustomRequest(outgoing, request.get_method().encode(), request.data or b"")
            loop = QEventLoop()
            reply.finished.connect(loop.quit)
            deadline = QTimer()
            deadline.setSingleShot(True)
            deadline.timeout.connect(reply.abort)
            deadline.start(max(1, int(timeout * 1000)))
            cancel = QTimer()
            cancel.setInterval(20)
            cancel.timeout.connect(lambda: reply.abort() if self.cancelled.is_set() else None)
            cancel.start()
            if not reply.isFinished():
                loop.exec()
            timed_out = not deadline.isActive()
            deadline.stop()
            cancel.stop()
            status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
            data = bytes(reply.readAll()) if reply.isReadable() else b""
            error = reply.error()
            reply.deleteLater()
            if self.cancelled.is_set():
                raise urllib.error.URLError("cancelled")
            if timed_out:
                raise TimeoutError()
            if status is not None and int(status) >= 300:
                raise urllib.error.HTTPError(request.full_url, int(status), "probe failed", {}, None)
            if error != QNetworkReply.NetworkError.NoError:
                raise urllib.error.URLError("network error")
            return io.BytesIO(data)

        target = dict(self._target, _probe_opener=open_url, _probe_cancelled=self.cancelled.is_set)
        try:
            result = self._probe(target)
        except Exception:  # noqa: BLE001 - 不把可能带凭据的异常交给 UI
            result = "没测通：这次没能完成测试"
        finally:
            target.clear()
            self._target.clear()
        if not self.cancelled.is_set():
            self.result_ready.emit(result)


#: 还在跑的探测线程（模块级强引用 = "这条线程活到什么时候"的唯一持有者）。
#:
#: **为什么不用 Qt 父子关系**：线程曾以设置窗为 Qt 父对象，于是窗口被
#: `deleteLater` 拆掉时，`~QObject` 顺手删掉一个仍在跑的 `QThread`——Qt 6.11 的
#: `QThread::~QThread` 见线程仍在跑就 `qFatal`，整个进程 abort（0xC0000409），
#: 没有 Python 异常、没有日志。而窗口析构 / 父对象析构 / 应用退出都不走
#: `closeEvent`，`closeEvent` 那条"探测中不许关"的保护到不了这些路径。改成
#: "窗口不拥有线程、登记表拥有线程"之后，窗口怎么死都不会带走一条活线程。
_LIVE_PROBES: set[_ProbeThread] = set()


def shutdown_live_probes(wait_ms: int = 2000) -> int:
    """取消并等待所有仍在跑的探测线程，返回**没等到**的个数。

    给测试收口与退出路径用（与 `MovieLibrary._shutdown_live_for_tests` 同族防线）。
    这里不做"假装收干净"：等不到就如实报数——线程还在跑这件事本身是进程级的
    约束（`QThread::~QThread` 见到活线程直接 `qFatal`），不能靠返回值粉饰。
    """
    pending = 0
    for thread in tuple(_LIVE_PROBES):
        thread.cancelled.set()
        if thread.wait(wait_ms):
            _LIVE_PROBES.discard(thread)
            continue
        pending += 1
    return pending


#: 退出路径只接一次：`aboutToQuit` 允许多次 connect，重复接就是同一个退出收口跑多遍
_EXIT_HOOK_CONNECTED = False


def _install_exit_hook() -> None:
    """把 `shutdown_live_probes` 挂到应用退出信号上（第一次起探测线程时接一次）。

    **为什么必须挂**：窗口被 `deleteLater` 拆掉、父对象析构、`app.exec()` 返回这三条
    路径都不走 `closeEvent`，所以「探测中不许关」那条保护到不了它们；线程没有 Qt 父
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
    app.aboutToQuit.connect(shutdown_live_probes, Qt.ConnectionType.DirectConnection)
    _EXIT_HOOK_CONNECTED = True


class _SettingsStatus(QLabel):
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
        if flipped:
            # 这一句住在**钉底页脚条**里：页脚条的纵向策略也是 Fixed，父布局缓存了上一次
            # 的 sizeHint，光靠 `setVisible` 收不回去（实测 81 而不是 61，要 3 轮
            # `processEvents` 才收 ⇒ 页脚条里一截死白，滚动区同时少 20px）。
            # 见 `settings_rows.sync_height`。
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
        self._auto_discover_done = False
        self._drafts: dict[str, Draft] = {}
        #: 盘上那一份（最后一次读到的 / 最后一次提交回执给的）。判"这一笔到底改没改"只能
        #: 拿它比：草稿是用户的编辑缓冲，它本来就先于盘上那份（新增的模型直接落在草稿里，
        #: 与草稿比永远相等 ⇒ 一个字节都写不出去）。
        self._persisted: dict[str, dict] = {}
        # 「模型与连接」页的能力声明状态（H0-W63）。三份都是**这一页的**草稿：
        self._loaded_model_id = ""
        self._conflict = None
        self._loading = False
        # 即时写盘的串行队列（见 `_persist_document`）：`_writing` = 这一笔还在路上，
        # `_queued` = 排队等它的下一笔（`(reason, force)`）。同一份文档不许并发写（两笔的
        # `expectedRevision` 会一样，后到的那笔会被判成冲突）。
        self._writing = False
        self._queued: tuple[str, bool] | None = None
        # 窗口数值打完了才写盘：打字期间 `ModelFactsEditor.edited` 每个键都发，这里只记
        # "有一笔合法的改动等写入"（填坏了它不置位，见 `_on_facts_commit`）。
        self._facts_pending = False
        # 模型文档读不到时不做自动发现（见 `showEvent`）：没有那一条连接就发请求，
        # 只会得到一句"这个地址不像网址"，把"读不到设置"这条真原因顶掉。
        self._models_unreadable = False

        layout = column(self, spacing=0)
        self.tabs = QTabWidget(self)
        self.tabs.setObjectName("ai-settings-tabs")
        layout.addWidget(self.tabs, 1)

        # 状态行住在「模型」页的页脚里（页脚 = 状态行 + 待写密钥标记 + 「保存密钥」），
        # 由 `_build_models_page` 建；窗口这一层不再占一行。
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
        scroll.setWidget(body)
        return scroll, body, form

    def _page(self, namespace: str) -> tuple[QWidget, QVBoxLayout]:
        scroll, body, form = self._scroll_page(namespace)
        self.tabs.addTab(scroll, dict(PAGE_TITLES)[namespace])
        return body, form

    def _draft(self, namespace: str) -> Draft:
        if namespace not in self._drafts:
            self._drafts[namespace] = self._client.load(namespace)
        return self._drafts[namespace]

    def reload(self) -> None:
        """把两份文档读成控件。读不到就说读不到，不画一份空白当默认。"""
        failed: list[str] = []
        for namespace in (PAGE_MODELS, PAGE_EXECUTION):
            try:
                self._drafts[namespace] = self._client.load(namespace)
            except Exception as exc:  # noqa: BLE001 - 面板不能因为读失败就打不开
                log.warning("读取 %s 失败", namespace, exc_info=True)
                self.status.setText(human_error.for_config(
                    exc, hint="切到别的页再回来会重读"))
                # 读不到也要留一份**空草稿**：`_render_*` 与写盘都会回来取它，没有它
                # 整扇窗在建的时候就会抛（第一版就是这样——入口点了没反应）。空草稿不等于
                # 一份"没有配置"的假象：状态行一行不落地写着读不到的原因，而写盘会失败得
                # 同一样清楚。
                self._drafts[namespace] = Draft.blank(namespace)
                failed.append(namespace)
                continue
            self._persisted[namespace] = dict(self._drafts[namespace].document)
        self._models_unreadable = PAGE_MODELS in failed
        self._render_models()
        self._render_execution()
    # ------------------------------------------------------------ 模型与连接
    def _build_models_page(self) -> None:
        """「模型」页：`服务商` / `模型列表` / `密钥与测试` 三组 + 页脚（状态行 + 密钥动作）。

        三条口径：

        - **行结构只有一套**：三组都由 `settings_rows` 的三件套造；本函数不建卡片、不摆
          QVBoxLayout、不画分隔线，常显的行序与 `MODEL_LAYOUT` 同源，组 1 折叠区里那四行
          与 `MODEL_DETAIL_ROWS` 同源。
        - **文案一个中文字符都不写在这里**：全部取自 `settings_copy`（§1.2 文案的唯一
          出处）；探测结果的句子取自 `probe_copy`。
        - **页面上没有「保存」**（2026-11-25）：每一次改动自己就是一次写入，页脚只剩
          "写密钥"这一件事——那枚按钮只在密钥框里有内容时**出现**（空的时候它不存在，
          不是灰着），键写进去了它就跟着消失。页脚同时承载状态行与这条待写标记，
          "有东西还没写"与"写盘结果"因此落在同一个视线里。
        - **页脚钉在滚动区外面**（B7b）：页脚原来是页面里的最后一块，七个模型时页面
          874 高、正文只看得见 755，那枚按钮落在滚动区底部之外——用户原话「现在还没法
          保存」就是这件事。现在滚动区里只剩三组，页脚条在它下面、滚动时不动。
        - **首屏不再是四个下拉加一个地址框**（2026-11-24）：组 1 常显的只有"现在用哪
          一家"，接口地址、接口格式与认证方式收进组级折叠区，点展开才出现。
        """
        scroll, body, page = self._scroll_page(PAGE_MODELS)

        # ---- 组 1「服务商」
        self.connection_combo = SettingsCombo(body)
        self.connection_combo.setObjectName("ai-settings-connection")
        self.connection_combo.setAccessibleName(settings_copy.MODEL_CONNECTION_TITLE)
        _cap_combo(self.connection_combo)
        # 放开 `SettingsCombo` 出厂那 280 的封顶：这一行是整宽控件行，服务商标题被压到
        # 280 时 "invalid" 会被截成 "invali"（940 窗实测）。
        self.connection_combo.setMaximumWidth(UNBOUNDED)
        self.connection_combo.activated.connect(self._on_connection_selected)
        self.add_connection_button = QPushButton(settings_copy.MODEL_CONNECTION_ACTION, body)
        self.add_connection_button.setObjectName("ai-settings-add-connection")
        self.add_connection_button.setAutoDefault(False)
        # 按钮只占自己的宽度（`Minimum` 策略会跟着长），多出来的横向空间全留给服务商下拉：
        # 标题是"服务商 · 主机 · N 个模型"三段，被按钮挤窄就会截字。
        self.add_connection_button.setSizePolicy(QSizePolicy.Policy.Fixed,
                                                QSizePolicy.Policy.Fixed)
        self.add_connection_button.clicked.connect(self._on_add_connection)
        # 「添加服务商」放在行标题那一行的右端，下拉自己占满下面一整行：标题是
        # "服务商 · 主机 · N 个模型"三段，与按钮并排时在 940 窗下差 4px 就把
        # "invalid" 截成 "invali"（实测），拆成两行才真的不裁字。
        connection_row = SettingsRow(settings_copy.MODEL_CONNECTION_TITLE,
                                     settings_copy.MODEL_CONNECTION_DESC,
                                     control=_stacked(self.connection_combo),
                                     action=self.add_connection_button)

        self.provider_combo = SettingsCombo(body)
        self.provider_combo.setObjectName("ai-settings-provider")
        for name, protocol, url in PROVIDER_PRESETS:
            self.provider_combo.addItem(name, (protocol, url))
        provider_row = SettingsRow(settings_copy.MODEL_PROVIDER_TITLE,
                                   settings_copy.MODEL_PROVIDER_DESC,
                                   control=_readable_combo(self.provider_combo))

        self.base_url_edit = SettingsLineEdit(body)
        self.base_url_edit.setObjectName("ai-settings-baseurl")
        self.base_url_edit.setPlaceholderText("https://…/v1")
        # 接口地址是**整宽控件**：一个 https://… 的地址在 280px 里只看得见尾巴
        # （实测 940 窗下输入框显示 "i.example.invalid/v1"），用户会以为地址被截断了。
        base_url_row = SettingsRow(settings_copy.MODEL_BASE_URL_TITLE,
                                   settings_copy.MODEL_BASE_URL_DESC,
                                   control=_stacked(self.base_url_edit))

        self.protocol_combo = SettingsCombo(body)
        self.protocol_combo.setObjectName("ai-settings-protocol")
        for protocol, label in PROTOCOL_ITEMS:
            self.protocol_combo.addItem(label, protocol)
        self._protocol_row = SettingsRow(settings_copy.MODEL_PROTOCOL_TITLE,
                                         settings_copy.MODEL_PROTOCOL_DESC,
                                         control=_readable_combo(self.protocol_combo))

        # 「认证方式」：这条连接**怎么证明自己**是用户的一句话（`contracts/config.md` §6）。
        # 行常显、不按接口格式藏：能不能兑现由服务端校验（另外三种格式各有自己的凭据头，
        # 写 `none` 会被拒并点名路径），这一页不去复制那份名单——两处判据只要有一处先改，
        # 屏幕上就会出现一个存得下、跑不起来的开关。
        self.auth_combo = SettingsCombo(body)
        self.auth_combo.setObjectName("ai-settings-auth-mode")
        for mode, label in AUTH_MODE_CHOICES:
            self.auth_combo.addItem(label, mode)
        self._auth_row = SettingsRow(settings_copy.MODEL_AUTH_TITLE,
                                     settings_copy.MODEL_AUTH_DESC,
                                     control=_readable_combo(self.auth_combo))

        self.api_key_edit = SettingsLineEdit(body)
        self.api_key_edit.setObjectName("ai-settings-api-key")
        self.api_key_edit.setEchoMode(SettingsLineEdit.EchoMode.Password)
        # 密钥那一行归组 3（B7 裁定，见 `MODEL_LAYOUT`）：控件在这里建，行装进第三组。
        key_row = SettingsRow(settings_copy.MODEL_KEY_TITLE, settings_copy.MODEL_KEY_DESC,
                              control=_fit(self.api_key_edit))
        self._credential_ref = ""

        # ---- 组 1「服务商」：常显一行，接入细节收在折叠区里（2026-11-24）
        # `_details_auto_opened` 记住"折叠区是产品替用户展开的"：选「自定义」时自动展开，
        # 换回预设时再替用户收起来；用户自己点开的，产品不替他关。
        self._details_auto_opened = False
        self._connection_rows = (provider_row, base_url_row, self._protocol_row, self._auth_row)
        connection_detail, self._connection_separators = _detail_block(
            self._connection_rows, body)
        self._connection_group = SettingsGroup(
            settings_copy.MODEL_GROUP_CONNECTION, (connection_row,),
            detail=connection_detail)

        # ---- 组 2「模型」
        self.model_list = model_list.ModelList(body)
        self.model_list.default_requested.connect(self._on_default_requested)
        self.model_list.delete_confirmed.connect(self._on_delete_confirmed)
        self.model_list.delete_cancelled.connect(self._on_delete_cancelled)
        self.model_list.add_requested.connect(self._on_model_added)
        self.model_list.fetch_requested.connect(self._on_fetch_models)
        models_row = SettingsRow(settings_copy.MODEL_MODELS_TITLE,
                                 settings_copy.MODEL_MODELS_DESC,
                                 control=self.model_list)

        # 「能力与窗口」：整块收进**组级**折叠（规格 §2.1 第 4 条）。B7 裁定只留这一层
        # 折叠；2026-11-23（AUTO-MODEL Task B）之后这一块里只剩**一行可选窗口覆盖**
        # （能力与最大输出都由接口/目录自动填），而那一行只在自动链失败时出现。
        # 编辑器自带的「更多」壳在这一页不构造（`self_disclosure=False`）。
        self.model_facts = ModelFactsEditor(body, self_disclosure=False)
        self.model_facts.edited.connect(self._on_facts_edited)
        self._facts_row = SettingsRow(settings_copy.MODEL_FACTS_TITLE,
                                      settings_copy.MODEL_FACTS_DESC,
                                      control=_stacked(self.model_facts))
        self._models_group = SettingsGroup(settings_copy.MODEL_GROUP_MODELS, (models_row,),
                                           detail=self._facts_row)

        # ---- 组 3「密钥与验证」
        self.inference_probe_check = SettingsCheck("", body)
        self.inference_probe_check.setObjectName("ai-settings-inference-probe")
        self.inference_probe_check.setChecked(True)
        self.inference_probe_check.setAccessibleName(settings_copy.MODEL_VERIFY_TITLE)
        verify_row = SettingsRow(settings_copy.MODEL_VERIFY_TITLE,
                                 settings_copy.MODEL_VERIFY_DESC,
                                 control=self.inference_probe_check)
        self.test_button = QPushButton(settings_copy.MODEL_TEST_ACTION, body)
        self.test_button.setObjectName("ai-settings-test")
        self.test_button.setAutoDefault(False)
        self.test_button.clicked.connect(self._on_test_connection)
        test_row = SettingsRow(settings_copy.MODEL_TEST_TITLE, settings_copy.MODEL_TEST_DESC,
                               action=self.test_button)
        self._keys_group = SettingsGroup(
            settings_copy.MODEL_GROUP_KEYS, (key_row, verify_row, test_row))

        # ---- 页脚：待写密钥标记 + 状态行 + 「保存密钥」（有内容才出现）
        footer = QWidget(body)
        footer.setObjectName("ai-settings-model-footer")
        foot = column(footer, spacing=8)
        self.unsaved_mark = QLabel("", footer)
        self.unsaved_mark.setObjectName("ai-settings-unsaved")
        self.unsaved_mark.setWordWrap(True)
        self.unsaved_mark.hide()
        self.status = _SettingsStatus(footer)
        self.status.setObjectName("ai-settings-status")
        self.status.setWordWrap(True)
        self.status.hide()
        # CAS 冲突之后才出现：把「以我的为准再存」接在 `rebase_after_conflict` 上
        # （规格 §3.3，那个方法在此之前产品里零调用）。
        self.rebase_button = QPushButton(settings_copy.MODEL_SAVE_REBASE, footer)
        self.rebase_button.setObjectName("ai-settings-save-rebase")
        self.rebase_button.setAutoDefault(False)
        self.rebase_button.clicked.connect(self._on_rebase_and_save)
        self.rebase_button.hide()
        # 密钥是**唯一**需要按一次的动作（写系统凭据不可撤销，也不该在打字途中发生）：
        # 框里有字才出现，写进去就跟着消失——所以这一页上没有「保存」这两个字可用。
        self.save_key_button = QPushButton(settings_copy.MODEL_KEY_SAVE, footer)
        self.save_key_button.setObjectName("ai-settings-save-key")
        self.save_key_button.setAutoDefault(False)
        self.save_key_button.clicked.connect(lambda: self._on_save(PAGE_MODELS))
        self.save_key_button.hide()
        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(8)
        buttons.addStretch(1)
        buttons.addWidget(self.rebase_button)
        buttons.addWidget(self.save_key_button)
        foot.addWidget(self.unsaved_mark)
        foot.addWidget(self.status)
        foot.addLayout(buttons)

        self.model_page = SettingsPage(
            (self._connection_group, self._models_group, self._keys_group))
        page.addWidget(self.model_page)
        page.addStretch(1)
        # 页签 = 滚动区（只剩三组）+ 钉在底部的页脚条：滚动的是组面，页脚不跟着走。
        self.model_scroll = scroll
        self.model_footer = PinnedFooterBar(footer, page=self.model_page)
        models_tab = QWidget(self.tabs)
        models_tab.setObjectName("ai-settings-tab-models")
        shell = column(models_tab, spacing=0)
        shell.addWidget(scroll, 1)
        shell.addWidget(self.model_footer)
        self.tabs.addTab(models_tab, dict(PAGE_TITLES)[PAGE_MODELS])

        # ---- 即时生效：每个改动自己就是一次写入（`_persist_document`）
        # 下拉 / 按钮类当场写；文本输入只在**失焦或回车**那一次写（一次按键一次 PATCH
        # 是不可接受的）。密钥不在这条线上：它等页脚那一次显式动作。
        self.provider_combo.currentIndexChanged.connect(self._select_provider)
        self.provider_combo.activated.connect(lambda _index: self._persist_document())
        self.protocol_combo.activated.connect(lambda _index: self._persist_document())
        self.auth_combo.activated.connect(lambda _index: self._persist_document())
        self.base_url_edit.editingFinished.connect(self._persist_document)
        self.api_key_edit.textChanged.connect(lambda _text: self._sync_unsaved())
        if self.model_facts.window_edit is not None:
            self.model_facts.window_edit.editingFinished.connect(self._on_facts_commit)
        self.model_facts.window_combo.activated.connect(lambda _index: self._on_facts_commit())
        self._sync_protocol_row()

    def showEvent(self, event) -> None:  # noqa: N802 - Qt API
        """进页自动发现**一次**（规格 §3.2）：不阻塞、不重复、**不要求已有模型名**。

        改前的条件里带着"当前模型名非空"就返回，于是新建连接（模型表本来就空）永远不
        自动发现——那就是"还得自己填"的直接代码原因。现在唯一的前置是"有没有探测入口"
        （`_probe is None` 是自测面：没有探测端点，跳过即可，不抛、也不假发一次）。

        同一条缝还负责**鱼群页的凭据状态**：那一页在宿主构造时把钥匙串读取推迟到了窗口
        显示之后（与语音报时页同一套做法），这里补一拍。它自带"只排一次"的护栏，而
        `showEvent` 可能被反复触发。
        """
        super().showEvent(event)
        fish = getattr(self, "fish_widget", None)
        refresh = getattr(fish, "refresh_credentials_after_show", None)
        if callable(refresh):
            refresh()
        if self._auto_discover_done:
            return
        self._auto_discover_done = True
        if self._probe is None:
            return
        if self._models_unreadable:
            # 文档都没读到：连"这一条连接是谁、地址在哪"都不知道，发一次请求只会得到
            # 一句"这个地址不像网址"，把状态行里那句真原因（读不到设置）顶掉。
            return
        QTimer.singleShot(0, self._on_fetch_models)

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

    def _sync_model_list(self) -> None:
        """把草稿画到列表上，并把「能力声明」编辑器对准**在用**那一行。

        对准在用模型是一个取舍：能力声明编辑的是某一个模型，而列表本身没有"当前编辑
        项"这个概念（点一行不等于选了它）。在用模型是这一页上唯一被别的部位点名过的
        那一个（顶栏也显示它），所以它就是编辑目标；没有在用模型时落到第一个。

        编辑器里那几笔未保存的改动跨重画保留（与 `merge_discovered_models` 同一个做法），
        并且草稿按 **(连接, 模型)** 记账：换一条连接看到的是那条连接自己的草稿，绝不串
        过去。`edits` 必须**换一份 dict** 传进去——`reset` 会 `clear()` 自己那本账，直接
        传引用等于当场把草稿抹掉（改前这里就是这么空转的：加个模型/换条连接，用户刚填的
        数就没了）。
        """
        models = self._current_models()
        in_use = self._in_use_model_id()
        self._loaded_model_id = in_use or (str(models[0].get("id") or "") if models else "")
        self.model_facts.reset(models, self._loaded_model_id,
                               connection=self._connection_id,
                               edits=dict(self.model_facts.edits),
                               known=self._catalog_facts(models))
        self._sync_delete_row()

    def _sync_delete_row(self) -> None:
        """删除入口的判据：**在用的那一行不给按钮**（沿用 B3 之前 `_sync_delete_row`）。

        判据本身没变（`connectionId + modelId` 命中即在用），变的只是"给不给按钮"从
        "当前下拉的值"变成"这一行自己"——列表化之后必须一起做，否则会删错。
        """
        self.model_list.set_models(self._resolved_models(), in_use=self._in_use_model_id())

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
        if not self._loading:
            self._sync_detail_for_provider(bool(protocol))
        self._sync_protocol_row()
        if protocol and not self._loading:
            self.base_url_edit.setText(url)

    def _selected_protocol(self) -> str:
        preset, _ = self.provider_combo.currentData()
        return preset or self.protocol_combo.currentData()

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
        return " · ".join((name, host or settings_copy.MODEL_CONNECTION_NO_HOST, count))

    # ---- 读 ----------------------------------------------------------------
    def _render_models(self) -> None:
        draft = self._draft(PAGE_MODELS)
        connections = draft.document.get("connections") or []
        reference = draft.document.get("assistantModelRef") or {}
        selected = next((row for row in connections
                         if row.get("connectionId") == reference.get("connectionId")),
                        connections[0] if connections else {})
        self.connection_combo.clear()
        for connection in connections:
            self.connection_combo.addItem(
                self._connection_title(connection), str(connection.get("connectionId") or ""))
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
        self.model_list.clear_delete()
        self._loading = True
        protocol = str(current.get("protocol") or "openai_chat")
        self.base_url_edit.setText(str(current.get("baseUrl") or ""))
        self._credential_ref = str(current.get("credentialRef") or "")
        self.api_key_edit.clear()
        matched = self.provider_combo.count() - 1
        for index in range(self.provider_combo.count() - 1):
            if self.provider_combo.itemData(index) == (protocol, self.base_url_edit.text()):
                matched = index
                break
        self.provider_combo.setCurrentIndex(matched if current else 0)
        self.protocol_combo.setCurrentIndex(max(0, self.protocol_combo.findData(protocol)))
        # 认证方式：文档里没有这一格就是 `bearer`（旧连接一字不变），认不出的值也不猜——
        # 落到默认那一项，写盘时按"没有这一格"处理（服务端本来就会拒这种值）。
        stated_auth = str(current.get("authMode") or AUTH_MODE_DEFAULT).strip().lower()
        self.auth_combo.setCurrentIndex(max(0, self.auth_combo.findData(stated_auth)))
        self._loading = False
        self._facts_pending = False
        # 这一家是自己填地址的那一种 ⇒ 接入细节本来就是它的一部分（地址与接口格式都要人
        # 自己定），展开；认得出是预设的那一家 ⇒ 收起，首屏只留"现在用哪一家"。
        self._sync_detail_for_provider(bool(self.provider_combo.currentData()[0]))
        self._sync_protocol_row()
        self._sync_model_list()
        self._sync_unsaved()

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

    # ------------------------------------------------------- 从别处跳进来（2026-11-23）
    def focus_model_target(self, connection_id: str, model_id: str = "",
                           state: str = "") -> bool:
        """把这一页落到**指定的连接**，并把焦点放进要补的那一格。

        谁调它：鱼群页那一行「去补密钥 / 补上下文」。产品那边已经知道缺的是哪条连接、
        哪个模型、缺哪一项，所以这一跳不该让用户自己在下拉里找。

        三条边界：

        * 密钥框里有没保存的字时**不切连接**（那条既有规则：不能把密钥写到另一条连接）；
        * 连接已经不在文档里 ⇒ 说清是哪一个不在了，返回 False（不猜一条相近的）；
        * 缺窗口那一档要看那一行**此刻**是不是真的可填（自动链知道窗口时它是隐藏的），
          隐藏就退回到密钥框，不把焦点塞进一个看不见的控件。
        """
        from . import model_caps

        if self.api_key_edit.text().strip():
            self.status.setText(settings_copy.MODEL_KEY_FIRST_SWITCH, tone="warn")
            return False
        index = self.connection_combo.findData(str(connection_id or ""))
        if index < 0:
            # 这一家已经不在文档里：屏幕上没有任何"它叫什么"的读数（下拉里没有那一项），
            # 所以只能照调用方给的标识说 —— 说"某一条"等于让用户自己去猜是哪一条。
            self.status.setText(
                settings_copy.MODEL_JUMP_MISSING.format(connection=connection_id), tone="warn")
            return False
        # 落点话里点名的是**下拉上那一行字**（`名字 · 地址 · N 个模型`），不是内部 id：
        # 用户认得的是"低价ds · api.deepseek.com · 1 个模型"，不是 `conn:9f3…`。
        shown = self.connection_combo.itemText(index) or str(connection_id or "")
        self.connection_combo.setCurrentIndex(index)
        self._on_connection_selected(index)
        wanted = str(model_id or "").strip()
        if wanted and state == "missing_limits":
            self.model_facts.select(wanted, connection=str(connection_id or ""))
            edit = self.model_facts._numbers.get(model_caps.CONTEXT_WINDOW_KEY)
            row = getattr(self.model_facts, "window_row", None)
            if edit is not None and row is not None and not row.isHidden():
                edit.setFocus(Qt.FocusReason.OtherFocusReason)
                self.status.setText(settings_copy.MODEL_JUMP_WINDOW.format(model=wanted), tone="")
                return True
        self.api_key_edit.setFocus(Qt.FocusReason.OtherFocusReason)
        self.status.setText(
            settings_copy.MODEL_JUMP_KEY.format(connection=shown), tone="")
        return True

    def _on_connection_selected(self, index: int) -> None:
        if self._loading or index < 0:
            return
        connection_id = str(self.connection_combo.itemData(index) or "")
        if not connection_id or connection_id == self._connection_id:
            return
        if self.api_key_edit.text().strip():
            self.connection_combo.setCurrentIndex(self.connection_combo.findData(self._connection_id))
            self.status.setText(settings_copy.MODEL_KEY_FIRST_SWITCH, tone="warn")
            return
        self._capture_current_connection()
        self._load_connection(connection_id)
        # 换一家也是一次改动：先把**原来那一家**的表单捕获回它自己（上一行），再写盘。
        # 于是"在 A 上填了两格、直接换到 B"这一笔不会丢，也不会被记到 B 头上。
        self._persist_document()

    def _on_add_connection(self) -> None:
        if self.api_key_edit.text().strip():
            self.status.setText(settings_copy.MODEL_KEY_FIRST_ADD, tone="warn")
            return
        import uuid

        document = self._capture_current_connection()
        connection_id = f"conn:{uuid.uuid4().hex}"
        connection = {
            "connectionId": connection_id,
            "protocol": "openai_chat",
            "baseUrl": "https://api.deepseek.com/v1",
            "models": [],
        }
        document["connections"].append(connection)
        self.connection_combo.addItem(self._connection_title(connection), connection_id)
        self.connection_combo.setCurrentIndex(self.connection_combo.count() - 1)
        self._load_connection(connection_id)
        # 新加的这一家还没选过是哪一家：把接入细节展开，用户一进来看得见地址与「常用
        # 服务商」这两格——否则首屏只有"未填地址 · 0 个模型"，没地方下手。
        self._connection_group.set_detail_open(True)
        self._persist_document(settings_copy.MODEL_NEW_CONNECTION)

    def _on_facts_edited(self) -> None:
        """能力与窗口那一行有改动：只记"有一笔等写入"，**不**在打字期间写盘。

        数值框每敲一个键都会发一次 `edited`；真正的写盘落在失焦 / 回车（`editingFinished`）
        或预设下拉选中的那一刻——见 `_on_facts_commit`。一次按键一次 PATCH 是不可接受的。
        """
        self._facts_pending = True

    def _on_facts_commit(self) -> None:
        """打完了（或选完预设）才写：**填坏了不写**，行内已经说了原因。"""
        if not self._facts_pending:
            return
        self._facts_pending = False
        if self.model_facts.error_label.text().strip():
            return
        self._persist_document()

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
            # 与状态行同一格、同一个缺陷：页脚条缓存了带标记的高（实测 81 而不是 61，
            # 要 3 轮 `processEvents` 才收）。见 `settings_rows.sync_height`。
            sync_height(mark)
        # 页脚那枚「保存密钥」跟着同一件事显隐：框里没字时它**不存在**（不是灰着），
        # 所以这一页上没有可点的「保存」。
        self.save_key_button.setVisible(pending)
        if flipped:
            sync_height(self.save_key_button)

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
        self.status.setText(settings_copy.MODEL_DELETE_CANCELLED)

    def _start_probe(self, *, purpose: str, inference: bool) -> None:
        """一次真实探测：**读列表**（`purpose="fetch"`）或**按开关验推理**（`"test"`）。

        两条指令共用同一条线程与同一套收口（`_probe_result` / `_probe_finished`），差别
        只有 `inferenceProbe` 与"请求中说哪句话"。抽到一处是因为"获取模型不许顺手推理"
        这条口径只能有一个实现——旧实现在取模型时把用户的复选框临时关掉再打开，那一瞬间
        屏幕上的开关与真实请求不是一件事。
        """
        if self._probe is None:
            self.status.setText(settings_copy.MODEL_PROBE_UNAVAILABLE, tone="fail")
            return
        if self._probe_thread is not None:
            return
        self._probe_purpose = purpose
        # P2 #9：地址先规范化再回填（用户只给 base host 也行，写明的路径原样保留）；
        # 只有服务商=自定义（协议还没定）时才给候选，让探测自己认出是哪一种协议。
        base_url = normalize_base_url(self.base_url_edit.text())
        if base_url and base_url != self.base_url_edit.text().strip():
            self.base_url_edit.setText(base_url)
        preset, _ = self.provider_combo.currentData()
        target = {
            "protocol": self._selected_protocol(),
            "baseUrl": base_url,
            "credentialRef": self._credential_ref.strip(),
            "apiKey": self.api_key_edit.text().strip(),
            "modelId": self._loaded_model_id or "",
            "inferenceProbe": bool(inference),
        }
        if not preset:
            target["protocolCandidates"] = AUTO_PROTOCOL_ORDER
        self._probe_connection_id = self._connection_id  # 探测期间可能被切走，用于核对
        if purpose == "fetch":
            self.model_list.set_busy(True)
            self.test_button.setEnabled(False)
            self.status.setText(probe_copy.PROBE_FETCH_PENDING)
        else:
            self.model_list.fetch_button.setEnabled(False)
            self.test_button.setText(probe_copy.PROBE_TEST_PENDING)
            self.test_button.setEnabled(False)
            self.status.setText(probe_copy.PROBE_TEST_PENDING)
        thread = _ProbeThread(self._probe, target, None)
        self._probe_thread = thread
        thread.result_ready.connect(self._probe_result, Qt.ConnectionType.QueuedConnection)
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
        "探测中不许关"的保护因此都轮不到；而 `QThread::~QThread` 见到仍在跑的线程
        会 `qFatal`。所以销毁之前必须在这里把线程收掉。等不到也不留悬念：线程没有
        Qt 父对象，窗口析构不会连带删它，结果由 `shutdown_live_probes` 兜底。
        """
        # 测试 seam：仅供测试注入，产品侧无调用
        thread = self._probe_thread
        if thread is None:
            return
        self._probe_thread = None
        thread.cancelled.set()
        thread.wait(2000)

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
        reported = {str(item.get("id") or ""): item.get("facts") or {}
                    for item in (facts or ()) if isinstance(item, Mapping)}
        added = 0
        for model_id in sorted({str(item).strip() for item in models if str(item).strip()}):
            if model_id in known:
                continue
            rows.append({"id": model_id, "facts": {
                key: {"state": "unknown", "source": model_caps.SOURCE_ABSENT}
                for key in model_caps.CONTRACT_KEYS
            }})
            added += 1
        # 端点自己报的窗口/输出/能力并进每一行（含已有的行）：用户说过的话不动。
        rows, _filled = model_caps.merge_rows(rows, provider=reported)
        rows.sort(key=lambda row: str(row.get("id") or "").casefold())
        current["models"] = rows
        if connections:
            connections[position] = current
        else:
            connections = [current]
        draft.document["connections"] = connections
        self._sync_model_list()
        if added:
            # 只有**真的新增了**才写盘。自动发现现在每次进页都会跑一次，远端清单与本地
            # 一样时再写一遍就是"页面自己动了东西"。新增的模型没有第二个动作可以等
            # （这一页没有保存按钮），所以发现即写盘。
            self._persist_document()
        return added

    @Slot(object)
    def _probe_result(self, result):
        # 如果连接已切换，忽略结果（合并到另一条连接就是写错地方）
        if hasattr(self, "_probe_connection_id") and self._probe_connection_id != self._connection_id:
            self.status.setText(settings_copy.MODEL_PROBE_IGNORED, tone="warn")
            return
        if self._probe_closing:
            return
        models = [str(item) for item in (getattr(result, "models", ()) or ())]
        added = (self.merge_discovered_models(
            models, facts=getattr(result, "facts", ()) or ()) if models else 0)
        if self._probe_purpose == "fetch":
            text = probe_copy.fetch_text(result, added=added, returned=len(models))
        else:
            # 「测一下」不报"新增了几个"：它问的是"这个地址这一套通不通"，不是清单同步。
            text = probe_copy.result_text(result)
        self._adopt_probe_receipt(result)
        self.status.setText(text, tone=probe_copy.tone_for(getattr(result, "kind", "")))
        tried = tuple(getattr(result, "tried", ()) or ())
        if not getattr(result, "ok", False) and len(tried) > 1:
            # 两种都对不上：把「接口格式」那一行点出来（它就在服务商=自定义时出现），
            # 让用户一次性指定，而不是反复点测试。
            self.status.setText(
                text + f" · 都不通时可以手动指定「{settings_copy.MODEL_PROTOCOL_TITLE}」这一行",
                tone="warn")

    def _adopt_probe_receipt(self, result) -> None:
        """把探测层**实际用了**的地址与接口格式回填到界面（P2 #9）。

        只回填真的变了的东西：地址规范化（补 `/v1`）写回输入框；自动识别出的格式写回
        「接口格式」下拉（阻塞信号，这不算用户编辑，不进草稿）。识别失败时什么都不改。
        """
        base_url = str(getattr(result, "base_url", "") or "")
        if base_url and base_url != self.base_url_edit.text().strip():
            self.base_url_edit.setText(base_url)
        protocol = str(getattr(result, "protocol", "") or "")
        if not getattr(result, "ok", False) or not protocol:
            return
        index = self.protocol_combo.findData(protocol)
        if index >= 0 and index != self.protocol_combo.currentIndex():
            blocked = self.protocol_combo.blockSignals(True)
            try:
                self.protocol_combo.setCurrentIndex(index)
            finally:
                self.protocol_combo.blockSignals(blocked)
            self._sync_protocol_row()

    @Slot()
    def _probe_finished(self):
        thread = self._probe_thread
        self._probe_thread = None
        self.test_button.setText(settings_copy.MODEL_TEST_ACTION)
        self.test_button.setEnabled(True)
        self.model_list.set_busy(False)
        if thread is not None:
            thread.wait()
            # 先摘登记表再交给 Qt 删：登记表是唯一的强引用持有者，摘早了会在线程
            # 还没跑完时把对象交给 Python 回收。
            _LIVE_PROBES.discard(thread)
            thread.deleteLater()
        if self._probe_closing:
            self._probe_closing = False
            self.done(QDialog.DialogCode.Rejected)

    def done(self, result):
        if self._probe_thread is not None:
            self._probe_closing = True
            self._probe_thread.cancelled.set()
            return
        super().done(result)

    def closeEvent(self, event):
        if self._probe_thread is not None:
            self._probe_closing = True
            self._probe_thread.cancelled.set()
            event.ignore()
            return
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
        try:
            self._drafts[PAGE_EXECUTION] = self._client.load(PAGE_EXECUTION)
        except Exception as exc:  # noqa: BLE001 - leave the existing draft intact on failure
            log.warning("设置保存后读不到工作目录：%s", exc)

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
            self.status.setText(settings_copy.MODEL_KEY_SAVE_FAILED)
            return False
        self._credential_ref = reference
        # 写进去就清空输入框：那一格与页脚那枚按钮说的都是"还没交出去的密钥"，
        # 交出去了它们就该一起消失（`_sync_unsaved` 按这一格的内容判显隐）。
        self.api_key_edit.clear()
        return True

    def _persist_document(self, reason: str = "", *, force: bool = False) -> None:
        """把这一页的草稿**立刻**写盘——即时生效，没有第二个动作可以等。

        **串行排队**（照上游 `u = x.then(...)` 那条口径）：前一笔还在路上时，后一笔只记
        "还要再写一次"（`reason` 被最新那一次覆盖），等前一笔回来再写。两个后果都是要的：

        * 同一份文档不会被两笔同时压在**同一个** `expectedRevision` 上（那第二笔会被服务端
          判成冲突，而它其实是用户自己刚改的）；
        * 连改两次之后盘上是**最后一次**的值——后一笔重新捕获表单，不自带旧快照。

        `reason` 是这次改动自己那句话（"已保存：「x」加进这一家了"）；没有就用回执那句
        "已保存 · 生效时机"。`force=True` 给「以我的为准再存」用：内容与草稿一致，但基线
        变了，那一笔必须发出去。
        """
        queued = self._queued or ("", False)
        self._queued = (reason, bool(force or queued[1]))
        if self._writing:
            return
        self._writing = True
        try:
            while self._queued is not None:
                pending_reason, pending_force = self._queued
                self._queued = None
                self._write_document(pending_reason, force=pending_force)
        finally:
            self._writing = False

    def _write_document(self, reason: str, *, force: bool = False) -> None:
        """队内那一笔：同一份草稿、同一套 CAS（`save_with_receipt_retry`）。"""
        draft = self._draft(PAGE_MODELS)
        document = self._compose(PAGE_MODELS, draft.document)
        if not force and self._conflict is None and document == self._persisted.get(PAGE_MODELS):
            # 这一笔什么都没改（失焦 / 只在同一条连接里点了点）：不写盘，也不刷状态行。
            # 冲突期间例外：草稿与盘上那份本来就不同，用户再改一次就该重试一次。
            return
        previous_model = self._in_use_model_id()
        draft.document = document
        try:
            self._refresh_client()
            result = self._client.save_with_receipt_retry(draft, attempts=2)
            if result.committed:
                from .ai_settings_entry import mirror_provider

                # 投影只在 `committed` 之后（规格 §3.3）：草稿里那一份还不算数。
                mirror_provider(self._config, result.document)
                self._persisted[PAGE_MODELS] = dict(result.document)
        except AiSettingsError as exc:
            self.status.setText(str(exc))
            return
        except Exception as exc:  # noqa: BLE001 - 传输失败要说出来
            self.status.setText(human_error.for_config(
                exc, hint="改一下再试一次", saving=True))
            return
        if result.committed:
            self._forget_conflict()
            switched = _model_switched_note(result.document, previous_model)
            self.status.setText(
                _commit_text(result, reason=reason, extra="" if reason else switched), tone="ok")
            self.models_saved.emit()
            self.saved.emit()
            return
        # 冲突：草稿留着（`draft.document` 已经是用户写的那份，revision 没有前进），旁边
        # 说清别人写进去了什么，并把「以我的为准再存」接上 `rebase_after_conflict`——它在此
        # 之前产品里零调用：冲突能看见，却没有一条"我说了算"的路可走。
        self._conflict = result
        self.rebase_button.show()
        self.status.setText(result.difference_text() or settings_copy.MODEL_CONFLICT)

    def _refresh_client(self) -> None:
        """写盘前先看一眼那条连接还能不能用（离线后重启：配置服务换了进程）。

        P1-B：拿得到新连接就换掉 client，拿不到就照旧用原来那份试一次——这里只负责
        "能换就换"，失败不影响写盘。
        """
        owner = getattr(self, "_settings_owner", None)
        if owner is None:
            return
        try:
            from .ai_settings_entry import connection_for

            self._client = AiSettingsClient(connection_for(owner), config=self._config)
        except Exception:  # noqa: BLE001 - 换不到就用原 client 试一次
            pass

    def _persist_workspace(self, namespace: str, *, workspace_only: bool = False) -> None:
        """对话偏好页那一次写入（工作区身份由顶栏选择器提交，本窗只是执行者）。"""
        draft = self._draft(namespace)
        previous_id = _workspace_id_of(draft.document)
        try:
            self._refresh_client()
            draft.document = self._compose(namespace, draft.document)
            result = self._client.save_with_receipt_retry(draft, attempts=2)
        except AiSettingsError as exc:
            self.status.setText(str(exc))
            return
        except Exception as exc:  # noqa: BLE001 - 传输失败要说出来
            self.status.setText(human_error.for_config(
                exc, hint="改一下再试一次", saving=True))
            return
        if result.committed:
            moved = _workspace_moved_note(previous_id, _workspace_id_of(draft.document))
            self._persisted[namespace] = dict(draft.document)
            self.status.setText(_commit_text(result, extra=moved), tone="ok")
            self._forget_conflict()
            if workspace_only:
                self._render_execution()
            else:
                self.reload()
            self.saved.emit()
            return
        self.status.setText(result.difference_text() or settings_copy.MODEL_CONFLICT)

    def _forget_conflict(self) -> None:
        self._conflict = None
        self.rebase_button.hide()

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
