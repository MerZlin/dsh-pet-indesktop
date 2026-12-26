# -*- coding: utf-8 -*-
"""状态行下的**问题/提示行**（A2 的显式关闭 + A6 的一行多条独立事实）。

（本文件是在结构闸门 `ASSISTANT_PANEL_PY_LINE_BUDGET` 之下，把这条提示行的控件、
状态与全部方法从 `pet/assistant/panel.py` 搬出来的职责模块；方法名、属性名、文案与
调用点逐字不变，面板只通过 `ProblemNoticeMixin` 拿到同一份实现。）

为什么这条行值得单独一个模块：它管的是**两条会互相打架的规则**，而两者都出过事故：

1. **普通提示与问题提示不是一种东西**。普通提示（"附件已加入"这类一句话的事实）5 秒
   自己消失；附件不能被确认、记账没落盘这类**问题**必须一直看得见，直到用户自己动手
   或换会话。所以普通提示既不许顶掉问题行，5 秒定时器也不许清掉问题行——"自动消失的
   失败提示等于没说"。
2. **一行可以同时挂好几条各自独立的问题**（A6）。键 → 那句话，谁做了对应的动作谁撤
   自己那一条（换附件撤附件那条、存好草稿撤草稿那条），绝不顺手撤掉别人的。同一句话
   不许在屏上出现两遍：状态行已经写着的句子由状态行说，事实仍留在登记表里，所以下一轮
   状态被常态文案覆盖之后，这句话会**自己回到屏上**（这正是"不会被常态文案吞掉"）。

搬出来还带来一个好处：这两条规则现在可以用一个最小宿主单独测（见
`tests/test_assistant_problem_notice.py`），不必每次都拉起整个助手面板。
"""

from __future__ import annotations

import re
from typing import Any

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QToolButton, QWidget

from . import theme
from .chrome import tinted_icon
from .search_enable import save_web_search, web_search_config, web_search_requested

#: 状态行那条**持续可见**提示现在在说什么（`""` = 没有；`"problem"` = 附件/回合问题；
#: `"draft"` = 草稿问题）。存这个只为一件事：草稿存好了可以撤掉自己那一条，
#: 但绝不能顺手撤掉别人的问题（自动消失的失败提示等于没说，说错话同样坏）。
NOTICE_KIND_DRAFT = "draft"
NOTICE_KIND_PROBLEM = "problem"
#: 附件本身的问题（拖进来的格式不支持、超限、读完就没了、盘上那份被删/被改）：
#: 这类提示说的是"这一批附件不能用"，所以用户移除/补齐附件之后它自己就该收起来。
NOTICE_KIND_ATTACHMENT = "attachment"

#: A6：持久问题行上的**键**。一行可以同时挂好几条各自独立的事实（附件 / 草稿 /
#: 保存失败 / 补充未生效 / 恢复读不出来），键只决定一件事：谁做了什么事之后，**它自己**
#: 那一条可以收起来。没有这套键的时候后写的那条会把前一条顶掉，"同一屏两个问题"就只能
#: 看见一个（用户原话里那句"错误一闪就没了"的同一个根）。
PROBLEM_ATTACHMENT = NOTICE_KIND_ATTACHMENT       # 换附件 / 移除附件
PROBLEM_DRAFT = NOTICE_KIND_DRAFT                 # 存草稿成功
PROBLEM_SAVE = "save"                             # 换会话 / 用户自己点掉
PROBLEM_SUPPLEMENTS = "supplements"               # 取回补充 / 换会话
PROBLEM_RECOVERY = "recovery"                     # 下一次恢复扫描成功
#: 回合回退（`/undo` 与卡上的「撤回这一轮」）：撤不回来/撤了一半的事实留在这里，
#: 下一句「完成」不会把它顶掉；撤成功一次就自己收起来。
PROBLEM_REWIND = "rewind"
#: 这一轮**没有任何独立判据判定过**（D4.5-A8）：终态是 `failed·verification_inconclusive`，
#: 既不是做成也不是没做成。它挂在问题行上而不是只进 tooltip，因为"缺一条判据"是用户
#: 自己动手才能补的事（声明一条检查命令），会自动消失的提示等于没说。下一轮派发时收起。
PROBLEM_VERIFICATION = "verification"
#: Harness 回合的**连接/消费故障**（H0-F06）：这一轮的执行结果尚未确认，用户得自己
#: 核对后再决定要不要重做。常显，且只有「重新连接」接上或用户自己点掉才收起。
PROBLEM_FAULT = "harness_fault"
#: 审批应答没被服务端确认（H0-F11）：卡片不许写"已允许/已拒绝"，事实挂在这里——
#: 用户得自己去核对服务端的审批状态。下一次确认的应答或换会话时收起。
PROBLEM_APPROVAL = "harness_approval"
#: 本分支**有一份计划，但这次读不出来**（H0-W5b②）：底栏清单收起与"本来就没有计划"
#: 在屏上逐像素相同，用户会以为模型什么都没写。读成了或换会话时收起。
PROBLEM_PLAN_UNREADABLE = "harness_plan"
#: 已批准的计划**这次没有自动开始**（用户在这一轮还在跑时按了停止）：那份"等收口再派发"
#: 的批准被撤掉，用户得自己发一句「继续」。计划版本与批准状态都没有被改写。
PROBLEM_PLAN_START = "approved_plan_start"
#: 转向之后那份计划**被改写了没有**（真实能力矩阵 2026-12-10 · steer_cancel R3）。
#: 判据与措辞在 `harness_steer_plan`：改写过的给一条回执（作废了哪几步、新增了哪几步），
#: 没改写的给一条常显问题行。两句话共用一个键——说的是同一件事，只是结论相反；
#: 下一轮**没有转向**的终态把它收起来（与 `harness_lane.PROBLEM_PLAN_ADOPT` 同一条规则）。
PROBLEM_PLAN_STEER = "plan_steer"
#: 这一次插话（转向）**没有送到**（Astra §4：`submitResult.receipt.deliveryStatus` =
#: `undelivered`，或那一格读不懂）。它说的不是计划有没有改写，而是"你刚才那句话根本
#: 没进这一轮"——用户必须自己重发，所以常显；送达/排队的那次不留问题（排队不是失败）。
#: 与 `PROBLEM_PLAN_STEER` 分成两个键：一句话没送到时，"计划有没有被改写"这件事
#: 压根不成立，两句话不能互相顶掉，也不能合成一句。
PROBLEM_STEER_DELIVERY = "steer_delivery"
#: 关窗选了「继续跑」的那条连接，重开面板时**探不通**（服务端没应答）：这一次按新连接
#: 打开，上一轮的结果还在侧栏那条会话里。用户得知道这件事，否则会以为那一轮被丢了。
#: 用户点掉或换会话时收起（与其余问题行同一条规则）。
PROBLEM_HARNESS_KEPT = "harness_kept"
PROBLEM_WEB_SEARCH = "web_search"
#: 自动压缩熔断（P2 #10）：连着失败到上限之后，这一行带一枚「再试一次」。
PROBLEM_COMPACTION = "compaction"


class ProblemNoticeMixin:
    """状态行下方的提示行（普通提示 5 秒 / 问题行常显）。

    宿主需要提供：``state_label``（状态行 QLabel，只读它的文字用于去重）与一个已经
    ``super().__init__()`` 过的 QWidget（本 mixin 不定义 ``__init__``）。宿主在构建期调
    :meth:`_build_problem_notice_row` 建出这一行；其余方法都是它的日常操作。
    """

    # ---- 构建 -----------------------------------------------------------
    def _build_problem_notice_row(self, parent: QWidget, layout) -> None:
        """建出提示行（文字 + 关闭键）并初始化三个状态位。

        A2：提示条多一枚**显式关闭**。问题提示不会自己消失（自动消失的失败提示等于
        没说），所以必须给用户一个关掉它的手段——"移除附件 / 补齐文件 / 自己点掉"
        三条路都留在用户手里。行本身空着时整行不占位。
        """
        self.notice_row = QWidget(parent)
        self.notice_row.setObjectName("assistant-notice-row")
        notice_layout = QHBoxLayout(self.notice_row)
        notice_layout.setContentsMargins(0, 0, 0, 0)
        notice_layout.setSpacing(6)
        self.attachment_notice = QLabel("", self.notice_row)
        self.attachment_notice.setObjectName("assistant-attachment-notice")
        self.attachment_notice.setWordWrap(True)
        self.attachment_notice.setTextFormat(Qt.TextFormat.PlainText)
        notice_layout.addWidget(self.attachment_notice, 1)
        # 这一颗是**问题行自己的动作位**：改前它写死成「启用联网搜索」并只服务那一条，
        # 现在文案与回调都取自登记表（`_problem_actions`），联网搜索只是其中一条。
        self._notice_action = QPushButton("启用联网搜索", self.notice_row)
        self._notice_action.setObjectName("assistant-enable-web-search")
        self._notice_action.setCursor(Qt.CursorShape.PointingHandCursor)
        self._notice_action.setAutoDefault(False)
        self._notice_action.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._notice_action.hide()
        self._notice_action_callback = None
        self._notice_action.clicked.connect(self._on_notice_action_clicked)
        notice_layout.addWidget(self._notice_action, 0, Qt.AlignmentFlag.AlignTop)
        self.notice_close = QToolButton(self.notice_row)
        self.notice_close.setObjectName("assistant-notice-close")
        self.notice_close.setFixedSize(18, 18)
        self.notice_close.setIcon(tinted_icon(
            self.notice_close, "remove", theme.INK_MUTED, 12))
        self.notice_close.setIconSize(QSize(12, 12))
        self.notice_close.setCursor(Qt.CursorShape.PointingHandCursor)
        self.notice_close.setToolTip("关闭提示")
        self.notice_close.setAccessibleName("关闭提示")
        self.notice_close.setAutoRaise(True)
        self.notice_close.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        notice_layout.addWidget(self.notice_close, 0, Qt.AlignmentFlag.AlignTop)
        self.notice_row.hide()
        layout.addWidget(self.notice_row)
        # 两条提示不是一种东西：普通提示 5 秒自己消失；**问题提示**（附件不能被确认、
        # 记账没落盘）必须一直看得见，直到用户自己动手或换会话。
        self._notice_persistent = False
        #: 「谁能撤掉哪一条」由 `self._problems` 的**键**决定（草稿存好了撤草稿那条、
        #: 附件换了撤附件那条），绝不顺手撤掉别人的问题。
        #: A6：这一行上**登记着的全部问题事实**（键 → (一句原文, 悬停明细)）。一份键
        #: 一份生命周期，所以保存失败/补充未生效/恢复读不出来可以同时挂着，互不顶掉。
        self._problems: dict[str, tuple] = {}
        #: 每条问题自己的动作（键 → (标签, 回调)）；渲染时取最近登记的那一个。
        self._problem_actions: dict[str, tuple] = {}
        #: 屏上这一刻显示的是不是"问题行渲染出来的内容"（普通提示不许被问题行顺手清掉）
        self._notice_from_problems = False
        #: 普通提示的过期令牌：旧提示的 5 秒定时器不许清掉后来那条新的普通提示
        self._notice_flash_seq = 0

    # ---- 动作位（P2 #10：每个键各自带"可继续动作"） --------------------
    def _bind_notice_action(self, action) -> None:
        """把动作位接到这一条问题上（`None` = 收起，一个像素都不占）。"""
        label, callback = action if action else ("", None)
        self._notice_action_callback = callback
        if action is None:
            self._notice_action.hide()
            return
        self._notice_action.setText(str(label or ""))
        self._notice_action.setAccessibleName(str(label or ""))
        self._notice_action.show()

    def _on_notice_action_clicked(self) -> None:
        """点动作位：回调是登记表里那一个（不做二次猜测，也不顺手清别人的问题）。"""
        callback = getattr(self, "_notice_action_callback", None)
        if callable(callback):
            callback()

    # ---- 读数 -----------------------------------------------------------
    def attachment_notice_text(self) -> str:
        """最近一次"被拒/超限"的可见原因（空串 = 没有提示）。"""
        return self.attachment_notice.text()

    def attachment_notice_is_persistent(self) -> bool:
        """现在这条提示是不是**不会自己消失**的那种（附件问题提示）。"""
        return bool(self._notice_persistent)

    # ---- 普通提示 -------------------------------------------------------
    def _flash_attachment_notice(self, message: str) -> None:
        """**普通提示**（一句话的事实，不是失败）：贴 5 秒，不弹模态框。

        A2：它不许盖掉已经挂在屏上的**问题提示**。问题提示说的是"你得动手"，用一句
        会自动消失的客套话把它顶掉，等于把失败藏了 5 秒——那正是这条提示要防的事。
        """
        text = str(message or "").strip()
        if not text:
            return
        if self._notice_persistent or getattr(self, "_problems", None):
            return  # 屏上已经有一条问题提示：它先说完
        self._notice_flash_seq = getattr(self, "_notice_flash_seq", 0) + 1
        token = self._notice_flash_seq
        self._notice_from_problems = False
        self.attachment_notice.setText(text)
        self._set_notice_visible(True)
        # 带上下文对象：面板销毁时定时器自动取消，不回调到已删控件
        QTimer.singleShot(
            5000, self.attachment_notice,
            lambda token=token: self._expire_flash(token))

    def _expire_flash(self, token: int) -> None:
        """5 秒定时器到点：只清**这一条**普通提示（后写的新提示不受旧定时器影响）。"""
        if token != getattr(self, "_notice_flash_seq", 0):
            return
        self._clear_attachment_notice()

    def _offer_web_search(self, text: str) -> bool:
        if (not web_search_requested(text)
                or web_search_config(self.config).get("enabled", False)):
            self._clear_problem(PROBLEM_WEB_SEARCH)
            return False
        self._web_search_request = (text, self.attachments.send_snapshot())
        if PROBLEM_WEB_SEARCH not in self._problems:
            self._set_problem(
                PROBLEM_WEB_SEARCH, "联网搜索未开启。启用后会记住此设置。",
                action=("启用联网搜索", self._enable_search_from_notice))
        return True

    def _enable_search_from_notice(self) -> None:
        if PROBLEM_WEB_SEARCH not in self._problems:
            return
        if not web_search_config(self.config).get("enabled", False):
            error = save_web_search(self.config, enabled=True)
            if error:
                # 失败**不撤入口**：这一条问题名下仍然挂着「启用联网搜索」，用户能当场再
                # 试一次（`_set_problem` 不传 action 就是"这条问题没有动作"，按钮会被收
                # 起来——那等于把唯一的重试路一起藏了，与任务记录页读不到时的「重试」
                # 同一条纪律：失败必须给一个能继续的动作）。
                self._set_problem(PROBLEM_WEB_SEARCH, error,
                                  action=self._problem_action(PROBLEM_WEB_SEARCH))
                return
        text, paths = self._web_search_request
        self._clear_problem(PROBLEM_WEB_SEARCH)
        host = getattr(self, "settings_host", None)
        window = getattr(host, "_ai_window", None)
        if window is not None:
            window.web_search.refresh_web_search()
        self._on_settings_saved()
        if (text == self.input_text().strip()
                and paths == self.attachments.send_snapshot()):
            self.send_message()

    # ---- 问题行 ---------------------------------------------------------
    def _show_attachment_problem(
            self, message: str, *, kind: str = NOTICE_KIND_PROBLEM) -> None:
        """**持续可见**的问题：附件不能被确认、附件被拒、记账没落盘、草稿没存下来。

        这类事情用户必须自己动手（重附 / 去掉附件 / 认了这次没有记录），所以它不
        跟普通提示一起 5 秒消失——自动消失的失败提示等于没说。`kind` 决定"用户做了
        哪件事之后它可以自己收起来"：`NOTICE_KIND_ATTACHMENT` 由换附件收，
        `NOTICE_KIND_DRAFT` 由存草稿收，`NOTICE_KIND_PROBLEM` 只能显式关掉或换会话。
        """
        self._set_problem(kind, message)

    def _set_problem(self, key: str, text: str, *, detail: str = "",
                     action: tuple[str, Any] | None = None) -> None:
        """记一条持续可见的问题事实（同一个键覆盖自己，不动别人的那一条）。

        与旧版的差别不是"多了一个控件"，而是**一行能挂好几件事**：保存失败、补充没
        生效、恢复读不出来可以同时挂在屏上，各自按自己的键收起来。

        `action`（2026-11-23，P2 #10）：这一条自己带的"可继续动作"`(标签, 回调)`。
        改前只有联网搜索那一条能挂按钮（`_notice_action` 写死），于是"压缩熔断"这类
        **用户能自己救回来**的状态只能干看着。现在每个键各自带，渲染取最近登记的那一个。
        """
        key = str(key or NOTICE_KIND_PROBLEM)
        message = str(text or "").strip()
        if not message:
            self._clear_problem(key)
            return
        self._problems[key] = (message, str(detail or "").strip())
        self._problem_actions[key] = action
        self._render_problems()

    def _problem_action(self, key: str):
        """这一条问题自己带的动作（`(标签, 回调)`；没有就是 `None`）。"""
        return getattr(self, "_problem_actions", {}).get(str(key or ""))

    def _clear_problem(self, key: str) -> bool:
        """撤掉自己那一条（别人那几条继续显示）；返回这次真的撤掉了没有。"""
        name = str(key or "")
        if self._problems.pop(name, None) is None:
            self._problem_actions.pop(name, None) if hasattr(self, "_problem_actions") else None
            return False
        self._problem_actions.pop(name, None) if hasattr(self, "_problem_actions") else None
        self._render_problems()
        return True

    def _render_problems(self) -> None:
        """按登记顺序渲染问题行，并且**同一句话不在屏上出现两遍**。

        A6 的去重规则：状态行已经写着的句子（例如刚刚那一轮的「保存失败 · 窗口已保留」）
        这里就不再重复——但事实本身留在登记表里，所以下一轮状态行被「完成」覆盖之后，
        这句话会**自己回到屏上**。这就是"不会被常态文案吞掉"的机制，不是两套文案。

        两条边界：屏上若是**普通提示**（`_flash_attachment_notice` 那类 5 秒客套话），
        这里不许把它抹掉（它自己有定时器）；只有"上一次渲染的是问题行"时收回才归这里。
        """
        state_text = self.state_label.text()
        rows = [(key, pair) for key, pair in self._problems.items()
                if key in (PROBLEM_WEB_SEARCH, PROBLEM_COMPACTION) or pair[0] not in state_text]
        action = next((self._problem_actions.get(key) for key, _pair in reversed(rows)
                       if self._problem_actions.get(key)), None)
        self._bind_notice_action(action)
        if rows:
            self.attachment_notice.setText(
                "\n".join(pair[0] for _key, pair in rows))
            self.attachment_notice.setToolTip(
                "\n".join(pair[1] for _key, pair in rows if pair[1]))
            self._notice_from_problems = True
            # 有事实登记着就不许被 5 秒的客套话顶掉（哪怕这一刻因为去重没显示）
            self._notice_persistent = True
            self._set_notice_visible(True)
            return
        self._notice_persistent = bool(self._problems)
        if self._problems:
            # 持久事实登记着，但这一句此刻正由状态行说着：普通提示不许留在屏上——
            # 它既不归状态行那条事实管，又会因为持久态挡住了 5 秒定时器而永远卡住。
            self._notice_flash_seq = getattr(self, "_notice_flash_seq", 0) + 1
            self._notice_from_problems = False
            self.attachment_notice.setText("")
            self.attachment_notice.setToolTip("")
            self._set_notice_visible(False)
            return
        if not self._notice_from_problems:
            return   # 屏上是普通提示：不归这里收
        self._notice_from_problems = False
        self.attachment_notice.setText("")
        self.attachment_notice.setToolTip("")
        self._set_notice_visible(False)

    # ---- 收尾 -----------------------------------------------------------
    def _attachment_rejection_text(self, message: str) -> str:
        """把附件拒收原因排成**按条可读**的几行，并收起托盘那行重复说明。

        托盘自己那行「N 个附件没有被接收：…」只报文件名；提示行已经有逐条原因与
        恢复动作（例如「去掉一份再试」）。两者同时在屏上等于同一件事说两遍，还把
        正文挤掉一截（P1-07）。已接收的附件仍由托盘的芯片清单独立显示。
        """
        parts = [part.strip() for part in re.split(r"[；\n]+", str(message or ""))
                 if part.strip()]
        tray = getattr(self, "attachments", None)
        note = getattr(tray, "rejected_note", None) if tray is not None else None
        names_text = ""
        if tray is not None and hasattr(tray, "rejected_note_text"):
            names_text = str(tray.rejected_note_text() or "").strip()
        if note is not None:
            note.hide()
        if not parts:
            return ""
        names = []
        if "：" in names_text:
            raw = names_text.split("：", 1)[1].strip()
            if raw.endswith("…"):
                raw = raw[:-1]
            names = [item for item in raw.split("、") if item]
        lines = []
        for part in parts:
            if names and not any(name in part for name in names) and "份图片没有收" in part:
                part = f"{'、'.join(names)}：{part}"
            lines.append(f"· {part}")
        return "\n".join(lines)

    def _on_attachment_rejected(self, message: str) -> None:
        """托盘收不了这个文件（格式不支持 / 超限 / 盘上那份坏了）：持续可见地说原因。"""
        self._show_attachment_problem(
            self._attachment_rejection_text(message), kind=NOTICE_KIND_ATTACHMENT)

    def _on_attachments_changed(self) -> None:
        """附件集合变了 = 用户移除或补齐了文件，上一条"附件有问题"不再成立。

        只收自己那一条（`NOTICE_KIND_ATTACHMENT`）：草稿问题、保存失败、补充未生效
        都不是换附件能解决的，不许跟着一起消失。
        """
        self._clear_problem(PROBLEM_ATTACHMENT)

    def _set_notice_visible(self, visible: bool) -> None:
        """提示条（文字 + 关闭键）整行显隐——两半必须同进同出。"""
        self.notice_row.setVisible(bool(visible))
        self.notice_row.updateGeometry()

    def _clear_attachment_notice(self) -> None:
        """5 秒定时器到点（普通提示自己消失；问题提示不许被它清掉）。"""
        if self._notice_persistent:
            return  # 问题提示不自动消失（5 秒定时器到点也不许清）
        self.attachment_notice.setText("")
        self._set_notice_visible(False)

    def _dismiss_attachment_notice(self) -> None:
        """用户**显式**关掉提示：只关提示，不碰输入、不碰附件、不改回合事实。"""
        self._reset_attachment_notice()

    def _reset_attachment_notice(self) -> None:
        """换会话/换面板/用户点掉/问题已不成立：清掉这一条。"""
        self._notice_flash_seq = getattr(self, "_notice_flash_seq", 0) + 1
        self._problems.clear()
        self._notice_action.hide()
        self._notice_persistent = False
        self._notice_from_problems = False
        self.attachment_notice.setText("")
        self.attachment_notice.setToolTip("")
        self._set_notice_visible(False)
