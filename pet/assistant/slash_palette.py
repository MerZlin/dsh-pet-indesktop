# -*- coding: utf-8 -*-
"""斜杠命令的候选面板（C2）：面板里的那一条条命令。

**它只做三件事**：把 :class:`pet.assistant.commands.Candidate` 画成一行（命令名 +
中文名 + 一句话说明 + 参数提示 + 危险档）、维护"现在选中第几行"、把"用户挑了这一行"
用信号交回面板。解析、过滤、执行一律不在这里——那是内核
(`pet.assistant.commands`) 与面板 (`pet.assistant.panel`) 的事。

**为什么单独一个控件文件**：`pet/assistant/panel.py` 已经是五千多行的骨架文件，而候选
面板是一个自成一体的视觉件（两行文字 + 选中态 + 高亮区间）。放进面板等于让"改一行
候选的排版"要在五千行里找位置；而它又必须是真 Qt 控件（要 QSS、要为键盘选择重绘），
所以它是 `pet/assistant/` 下的一个新模块——这里没有行预算。

**三条视觉纪律**（A1–A3 的语言）：

1. **无阴影**：`QGraphicsDropShadowEffect` 挂在会重绘的子树祖先上，任何子控件重绘都要
   把整棵子树重渲染进离屏缓冲再模糊（A1 已从抽屉整树删掉、A6 实测 10.1×）。浮起感靠
   1px 细线 + 白底 + 与输入框之间的 6px 留白，不靠投影。
2. **无动画**：没有 `QVariantAnimation`、没有 `QPropertyAnimation`、没有淡入淡出。
   面板出现就是出现（`show()`），选中态换行就是换行（QSS 属性）。
3. **令牌取色**：所有色值来自 `theme`（`INK`/`INK_MUTED`/`PRIMARY`/`PRIMARY_SOFT`/`FAIL_TEXT`/
   `WARN_TEXT`）、所有圆角来自 `RADIUS_*`、字号不小于 12px。高亮用的是**字色 + 字重**，
   不是一块色块——候选里的"命中了哪几个字"不该变成一排荧光笔。

**焦点**：面板与每一行都是 ``NoFocus``。键盘选择由面板在输入框的 `eventFilter` 里截获
（输入框自己一直是焦点持有者），所以候选面板的出现/消失绝不会把输入法的上屏位置
挪走——A2 修过的"组合态 Enter 被抢"就长在这个坑上。

**成本**：一次 `set_candidates` 只在"候选集合变了"时才重建行（签名比较）；同一个集合
里换选中项只改属性。所以打字过程中真正重建的次数 = 候选集合变化的次数，不是按键次数。
"""

from __future__ import annotations

from html import escape as _escape

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from . import commands as commands_mod
from . import theme

#: 一行候选的高度（两行文字：13px 名称行 + 12px 说明行 + 上下各 5px）。
ROW_HEIGHT = 46

#: 面板默认显示几条：**按声明表全量**（今天 14 条）。窗口装不下时由面板侧的
#: `_palette_max_rows` 按实际可用高度收，页脚如实说"还有 N 条"——静默截断会造出
#: "命令明明存在却搜不到"，那是比"面板高一点"更难查的故障。
#: 2026-10-31 上调 10 → 11：`/undo` 进场后声明表是 11 条，还按 10 收就等于把最后
#: 一条（`/help`）从"打个斜杠就能看见"的清单里挤掉。同日再上调 11 → 12：`/plan`
#: 进场后同理（`/help` 又会掉出清单）。这一条只是**上限**，窗口矮的时候仍由
#: `_palette_max_rows` 收行，所以"面板不许比窗口高"那条约束一个字都没松。
#: 2026-10-31（SLASH-3）上调 12 → 14：`/remember` `/workspace` 进场后声明表 14 条，
#: 还按 12 收就会把最后两条（`/workspace` 与 `/help`）挤出去。这次那条"承诺"有了机器
#: 判据：`tests/test_assistant_slash_ui.py::test_the_palette_cap_covers_every_declared_command`
#: 断言 `MAX_ROWS == len(BUILTIN_SPECS)`——加命令忘了改这里，那条用例就红。
MAX_ROWS = 14

#: 面板与输入框之间的留白（浮起感靠这段空白 + 1px 描边，不靠投影）。
PANEL_GAP = 6

#: 面板最窄宽度：再窄连 `/settings 助手设置` 都要省略成看不懂的样子。
MIN_WIDTH = 320


def _highlight(text: str, spans, *, color: str) -> str:
    """把 ``text`` 里 ``spans`` 覆盖的字符涂成 ``color``（**抬到 700**）后转成富文本。

    转义在**切片之后**逐段做：先把纯文本切成"高亮/不高亮"的段，再各自 `escape`，
    所以 ``<b>`` 这类正文永远不会被当成标记（用户在输入框里打的是字，不是 HTML）。
    ``spans`` 是半开字符区间，`Candidate` 保证落在 BMP 内（字符下标 == UTF-16 下标）。

    字重 700 与 QSS 里名称行的 500 成对：截图自审发现"只换色"时命中的那几个字几乎看不
    出来（`#495F99` 与 `#2E3458` 都是深蓝），所以高亮靠**字重 + 字色**两档，不靠色块。
    """
    source = str(text or "")
    if not spans:
        return _escape(source)
    pieces: list[str] = []
    cursor = 0
    for start, end in sorted(spans):
        start = max(cursor, min(int(start), len(source)))
        end = max(start, min(int(end), len(source)))
        if start > cursor:
            pieces.append(_escape(source[cursor:start]))
        if end > start:
            pieces.append(
                f'<span style="color:{color}; font-weight:700">'
                f"{_escape(source[start:end])}</span>")
        cursor = end
    if cursor < len(source):
        pieces.append(_escape(source[cursor:]))
    return "".join(pieces)


class SlashRow(QFrame):
    """候选面板的一行：命令名 + 中文名 +（别名）（参数提示）（危险档）/ 一句话说明。"""

    picked = Signal(int)

    def __init__(self, candidate, index: int, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-slash-row")
        self.setProperty("selected", False)
        self.setProperty("unavailable", False)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setFixedHeight(ROW_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._candidate = candidate
        self._index = int(index)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 5, 10, 5)
        layout.setSpacing(1)
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(8)

        # 五个标签**一次建好**，之后只改文字/显隐（`set_candidate`）。重建控件是这条
        # 路径上最贵的一段（实测一次 10 行整组重建 ≈4.6 ms），而打字过程中"候选集合变了"
        # 会发生好几次，所以行是复用的。
        self.name_label = QLabel(self)
        self.name_label.setObjectName("assistant-slash-name")
        self.name_label.setTextFormat(Qt.TextFormat.RichText)
        top.addWidget(self.name_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self.title_label = QLabel(self)
        self.title_label.setObjectName("assistant-slash-title")
        top.addWidget(self.title_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self.alias_label = QLabel(self)
        self.alias_label.setObjectName("assistant-slash-alias")
        self.alias_label.setTextFormat(Qt.TextFormat.RichText)
        top.addWidget(self.alias_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self.argument_label = QLabel(self)
        self.argument_label.setObjectName("assistant-slash-argument")
        top.addWidget(self.argument_label, 0, Qt.AlignmentFlag.AlignVCenter)

        top.addStretch(1)

        self.danger_label = QLabel(self)
        self.danger_label.setObjectName("assistant-slash-danger")
        top.addWidget(self.danger_label, 0, Qt.AlignmentFlag.AlignVCenter)

        layout.addLayout(top)

        self.summary_label = QLabel(self)
        self.summary_label.setObjectName("assistant-slash-summary")
        self.summary_label.setWordWrap(False)
        layout.addWidget(self.summary_label)

        for child in (self.name_label, self.title_label, self.summary_label,
                      self.alias_label, self.argument_label, self.danger_label):
            child.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        self.set_candidate(candidate, index)

    # ---- 内容 -------------------------------------------------------------
    def set_candidate(self, candidate, index: int) -> None:
        """换成另一条候选（同一批控件，只改文字与显隐）。

        「现在用不了」（`candidate.disabled`）只做两件事：整行降一档字色、第二行换成
        那句原因。**不新增控件**（行高、`ROW_HEIGHT`、复用池一行不改），也**不禁用**
        ——灰掉的行仍然可点可回车，点了由内核返回"为什么现在用不了"。
        """
        self._candidate = candidate
        self._index = int(index)
        spec = candidate.spec
        unavailable = candidate.unavailable
        # 属性只在**值变了**才动 + 只在变了才 repolish：打字过程中绝大多数候选的可用性
        # 不变，而 `unpolish/polish` 一次要重算整条 QSS 规则链（行是复用控件，不是新建）。
        if self.property("unavailable") is not unavailable:
            self.setProperty("unavailable", unavailable)
            style = self.style()
            if style is not None:
                style.unpolish(self)
                style.polish(self)
        self.name_label.setText(_highlight(
            candidate.label, candidate.spans,
            color=theme.INK_MUTED if unavailable else theme.PRIMARY))
        self.title_label.setText(candidate.title)
        if candidate.alias:
            self.alias_label.setText(
                "别名 " + _highlight(candidate.alias, candidate.alias_spans,
                                     color=theme.PRIMARY))
            self.alias_label.show()
        else:
            self.alias_label.setText("")
            self.alias_label.hide()
        if spec.takes_argument:
            self.argument_label.setText(spec.argument_hint)
            self.argument_label.show()
        else:
            self.argument_label.setText("")
            self.argument_label.hide()
        if spec.danger != commands_mod.DANGER_SAFE:  # 只有"只读"那一档不挂标签
            self.danger_label.setText(commands_mod.DANGER_LABELS[spec.danger])
            self.danger_label.setProperty("level", spec.danger)
            style = self.danger_label.style()
            if style is not None:
                style.unpolish(self.danger_label)
                style.polish(self.danger_label)
            self.danger_label.show()
        else:
            self.danger_label.setText("")
            self.danger_label.hide()
        self.summary_label.setText(candidate.disabled or candidate.summary)
        self.setAccessibleName(candidate.label)
        self.setAccessibleDescription(
            f"{candidate.title}：{candidate.disabled or candidate.summary}")

    # ---- 读 ---------------------------------------------------------------
    def candidate(self):
        return self._candidate

    def index(self) -> int:
        return self._index

    # ---- 选中态 -----------------------------------------------------------
    def selected(self) -> bool:
        return bool(self.property("selected"))

    def set_selected(self, selected: bool) -> None:
        selected = bool(selected)
        if self.selected() == selected:
            return
        self.setProperty("selected", selected)
        style = self.style()
        if style is not None:
            style.unpolish(self)
            style.polish(self)
        self.update()

    # ---- 鼠标 -------------------------------------------------------------
    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt API
        if (event.button() == Qt.MouseButton.LeftButton
                and self.rect().contains(event.position().toPoint())):
            self.picked.emit(self._index)
            event.accept()
            return
        super().mouseReleaseEvent(event)


class SlashPalette(QFrame):
    """候选面板：一列 :class:`SlashRow` + 页脚的"还有 N 条"。

    面板自己**不决定**什么时候出现（那是面板的事），它只回答"现在长什么样"与
    "选中的是哪一条"。激活（回车/点击）通过 :attr:`activated` 交回面板——补全还是执行
    由面板决定，候选面板不该知道发送语义。
    """

    activated = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-slash-palette")
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._candidates: tuple = ()
        self._rows: list[SlashRow] = []
        self._selected = 0
        self._truncated = 0
        self._signature: tuple | None = None

        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(6, 6, 6, 6)
        self._layout.setSpacing(1)

        self._rows_host = QWidget(self)
        self._rows_host.setObjectName("assistant-slash-rows")
        self._rows_layout = QVBoxLayout(self._rows_host)
        self._rows_layout.setContentsMargins(0, 0, 0, 0)
        self._rows_layout.setSpacing(1)
        self._layout.addWidget(self._rows_host)

        self.more_label = QLabel("", self)
        self.more_label.setObjectName("assistant-slash-more")
        self.more_label.hide()
        self._layout.addWidget(self.more_label)

    # ---- 数据 -------------------------------------------------------------
    def set_candidates(self, candidates, *, max_rows: int = MAX_ROWS) -> None:
        """换一份候选：**复用行控件**，只改文字与显隐（同一个集合里连这个都不做）。

        为什么复用而不是重建：一次 10 行整组重建实测 ≈4.6 ms（自带 QSS polish），而
        打字过程中"候选集合变了"会发生好几次；复用之后同一件事是几百微秒的 `setText`。
        """
        picks = tuple(candidates or ())
        shown = picks[:max(1, int(max_rows))]
        self._truncated = max(0, len(picks) - len(shown))
        # 签名带上 `disabled`：候选集合没变、但**可用性**变了（这一轮跑完了、忙起来了）
        # 时行必须重画，否则灰显会停在上一态（`_sync_slash_palette` 由 textChanged 驱动，
        # 输入没变时只有 force 那一路会再来一次，签名是唯一的判据）。
        signature = tuple((candidate.spec.name, candidate.disabled) for candidate in shown)
        self._candidates = shown
        if signature != self._signature:
            self._signature = signature
            self._resync_rows(shown)
            self._selected = 0
        else:
            self._selected = min(self._selected, max(0, len(shown) - 1))
        self._sync_selection()
        self.more_label.setVisible(self._truncated > 0)
        if self._truncated:
            self.more_label.setText(f"还有 {self._truncated} 条 · 继续输入可以收窄")
        self.setFixedHeight(self.preferred_height())

    def _resync_rows(self, shown) -> None:
        """把已有的行按新候选改一遍，缺的行补建，多的行隐藏（**不销毁**，留着复用）。

        隐藏的行不会被 `QVBoxLayout` 计入（`QWidgetItem::isEmpty` 认 hidden），所以面板
        高度只由"当前显示的行数"决定；下次候选变多时它们原样回来，一个控件都不用建。
        """
        for index, candidate in enumerate(shown):
            row = self._row_pool(index, candidate)
            row.set_candidate(candidate, index)
            if row.isHidden():
                row.show()
        for row in self._rows[len(shown):]:
            if not row.isHidden():
                row.hide()

    def _row_pool(self, index: int, candidate) -> SlashRow:
        """取第 index 行，没有就建一条（池子上限就是 MAX_ROWS，不会无限长）。"""
        if index < len(self._rows):
            return self._rows[index]
        row = SlashRow(candidate, index, self._rows_host)
        row.picked.connect(self._on_picked)
        self._rows_layout.addWidget(row)
        self._rows.append(row)
        return row

    def _on_picked(self, index: int) -> None:
        self.select(index)
        spec = self._candidates[index].spec if 0 <= index < len(self._candidates) else None
        if spec is not None:
            self.activated.emit(spec.name)

    # ---- 读 ---------------------------------------------------------------
    def candidates(self) -> tuple:
        return self._candidates

    def row_widgets(self) -> list:
        """现在**显示着**的行（池子里被隐藏的那些不算）。"""
        return list(self._rows[:len(self._candidates)])

    def current(self):
        if 0 <= self._selected < len(self._candidates):
            return self._candidates[self._selected]
        return None

    def current_index(self) -> int:
        return self._selected

    def selected_name(self) -> str:
        candidate = self.current()
        return "" if candidate is None else candidate.spec.name

    def truncated_count(self) -> int:
        return self._truncated

    # ---- 选中态 -----------------------------------------------------------
    def select(self, index: int) -> int:
        count = len(self._candidates)
        if not count:
            self._selected = 0
            return self._selected
        self._selected = max(0, min(int(index), count - 1))
        self._sync_selection()
        return self._selected

    def move(self, delta: int) -> int:
        """上下挪一格（到头回绕：10 条命令里从第一条按 Up 就是最后一条）。"""
        count = len(self._candidates)
        if not count:
            return self._selected
        return self.select((self._selected + int(delta)) % count)

    def _sync_selection(self) -> None:
        for position, row in enumerate(self.row_widgets()):
            row.set_selected(position == self._selected)

    # ---- 尺寸 -------------------------------------------------------------
    def preferred_height(self) -> int:
        """内容高度：行数 × 行高 + 页脚（有截断才占位）+ 上下内边距。"""
        rows = len(self._candidates)
        footer = 22 if self._truncated else 0
        return 12 + rows * ROW_HEIGHT + max(0, rows - 1) + footer

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return QSize(MIN_WIDTH, self.preferred_height())
