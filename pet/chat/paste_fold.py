# -*- coding: utf-8 -*-
"""输入框的长文本折叠，供聊天窗与助手面板共用。

收起的标签是 Qt 文档里一个内联对象，正文存于该对象的字符格式。绘制文字不参与身份
识别。光标只能落在对象两侧，选中它可整段剪切或删除，单独按退格/删除则先展开。
发送、草稿和复制共用正文投影，复制只展开选区内的对象。

展开时，字符和换行记录所属的粘贴范围。收起时保存光标所在的连续文档片段，连同其中
的嵌套折叠对象和编辑一起保留。格式随 Qt 文档参与撤销/重做，无独立注册表可失配。
setPlainText() 恢复的是普通文本，clear() 和整段替换由 Qt 同时清理撤销历史。

**标签紧邻处的输入让该段自动展开**（2026-11-27，输入法边界）。标签在文档里只是一个
`U+FFFC`：用户把光标贴到它边上打字时，正文一个字都不会丢，但屏上会出现「已粘贴…你好」
这种混排——那几个字落在内联对象的组合态边缘。要在标签旁边接着写，说明他正在编辑那段
上下文，折叠对他已经没有意义，于是这里让原文回到文档，之后就是普通文本编辑。判据只认
"用户自己的输入"：一次不带修饰键的按键、或一次输入法派发，若派发前光标就贴着某个标签、
这一下真的往文档里插进了字、且之后光标仍在同一段，就展开那**一个**（回车只是换行，标签
留在上一行，不算紧邻）。粘贴（Ctrl+V 带修饰键）、展开/收起这些本模块自己的文档改写、纯
光标移动都不会误触发，所以粘贴刚创建的标签不会立刻弹开。判据不取 `contentsChange`：
输入法上屏时 Qt 会把改动报成整段替换（实测一次上屏报 `position=0, removed=2, added=7`），
插入与标签的相对位置从信号里读不出来，而派发前的光标位置一直是对的。按键输入在同一
次派发里展开（光标按长度差映射回原处）：宿主在 textChanged 里重算行高，若推迟到下一轮
事件循环，宿主的重排请求会再晚一拍才结算。输入法上屏仍推迟到下一轮事件循环，不在输入法
的派发里改文档；那一拍按折叠身份重新定位（位置可能已漂）。

投影只有一份实现，走 `_runs` 的字符格式区间，**不移动光标**：光标落点会让 Qt 重排整段
并逐个重问内联对象尺寸。输入框逐键要读四遍全文（候选面板一次 + 发送键/行高/命令候选
三路 `textChanged`），所以整篇投影还按文档 revision 记一份：revision 覆盖内容与格式的
每次修改（含撤销与整段替换），同一拍里的第二、三次读直接命中，不再重算。

**折叠对象自带正文投影**（`_Fold.text`，收起那一刻算一次）：整篇投影因此不重新序列化
任何片段 —— 改前每段收起折叠每个 revision 都要把 `QTextDocumentFragment` 塞进临时文档
重抽一遍，20 段各 7 000 字实测 6.68–11.84 ms/次，正是"每敲一个字"的路径；改后同一构造
0.22–0.33 ms，与 14 万字纯文本的 2.03 ms 同阶。所以**输入长度不需要人为上界**：成本只与
正文长度线性相关，与折叠了几段无关。
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

from PySide6.QtCore import QMimeData, QSizeF, Qt, QTimer
from PySide6.QtGui import (
    QFontMetricsF,
    QPalette,
    QPyTextObject,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
    QTextDocumentFragment,
    QTextFormat,
)
from PySide6.QtWidgets import QPlainTextEdit

PASTE_FOLD_CHARS = 2000

_OBJECT = QTextFormat.ObjectTypes.UserObject.value + 1
_PAYLOAD = QTextFormat.Property.UserProperty.value + 1
_OWNERS = _PAYLOAD + 1
_ATOM = "\ufffc"  # Qt object replacement character
_KEEP = QTextCursor.MoveMode.KeepAnchor


def fold_label(chars: int) -> str:
    return f"已粘贴 {chars:,} 字 · 点击展开"


def should_fold(text: str) -> bool:
    return len(text or "") > PASTE_FOLD_CHARS


@dataclass(frozen=True, eq=False)
class _Fold:
    ident: int
    chars: int
    content: str | QTextDocumentFragment
    #: 这折叠的**正文投影**：收起那一刻算一次就留在这里。
    #:
    #: 不留的话整篇投影要按每个 revision 把每段 `QTextDocumentFragment` 塞进临时文档
    #: 重新抽一遍文本——20 段各 7 000 字的折叠实测 7.63 ms/次，而那正是"每敲一个字"
    #: 的路径（输入区逐键读四遍全文，同一 revision 里只有第一遍付这笔钱，但每个 revision
    #: 都要付一遍）。留下之后投影只剩一次 O(正文) 的拼接，与 Qt 自己的 `toPlainText()`
    #: 同阶，输入长度因此不需要人为上界。
    text: str


def _payload(fmt: QTextCharFormat) -> _Fold | None:
    if fmt.objectType() == _OBJECT:
        value = fmt.property(_PAYLOAD)
        if isinstance(value, _Fold):
            return value
    return None


def _owners(fmt: QTextCharFormat) -> tuple[int, ...]:
    return tuple(fmt.property(_OWNERS) or ())


def _runs(doc: QTextDocument, start: int, end: int) -> Iterator[tuple[int, int, QTextCharFormat, str]]:
    """给出与 [start, end) 相交的字符格式区间及其文本。坐标全程使用 Qt UTF-16。

    段落分隔符不属于任何 block 的片段，由这里补出来（`selectedText()` 原本负责这件事）。
    """
    block = doc.findBlock(start)
    while block.isValid() and block.position() < end:
        it = block.begin()
        while not it.atEnd():
            fragment = it.fragment()
            position = fragment.position()
            lo = max(start, position)
            hi = min(end, position + fragment.length())
            if lo < hi:
                text = _run_text(doc, fragment, lo, hi)
                yield lo, hi, fragment.charFormat(), text
            it += 1
        following = block.next()
        if following.isValid() and start < following.position() <= end:
            fmt = following.charFormat()
            # Qt may inherit the object's format for Return, but a paragraph break is never an object.
            fmt.setObjectType(QTextFormat.ObjectTypes.NoObject.value)
            yield following.position() - 1, following.position(), fmt, "\n"
        block = following


def _run_text(doc: QTextDocument, fragment, lo: int, hi: int) -> str:
    """一个片段的 [lo, hi) 文本。

    整片段时直接用 `fragment.text()`：此时 Python 下标与 Qt 的 UTF-16 下标不必换算。
    被选区切开的片段走 Qt 自己的 `selectedText()`——只有那里两个下标系统才真的不同
    （emoji 这类代理对按 UTF-16 记两个位置），用 Python 切片会切错。
    """
    position = fragment.position()
    if lo == position and hi == position + fragment.length():
        return _line_breaks(fragment.text())
    cursor = QTextCursor(doc)
    cursor.setPosition(lo)
    cursor.setPosition(hi, _KEEP)
    return _selected_text(cursor)


def _project(doc: QTextDocument, start: int, end: int, *, display: bool = False) -> str | None:
    """给出 [start, end) 的正文投影；整段没有内联对象时返回 None（交回 Qt 的普通文本路径）。

    只读字符格式区间：这里一旦去挪光标，Qt 就会重排整段、逐个重问内联对象尺寸。
    """
    # 没有折叠对象时一次片段都不用走：Qt 自己的纯文本比逐个片段过 Python 便宜两个数量级。
    # 用户真打出一个 U+FFFC 也只是白走一趟，结论不变。
    if _ATOM not in doc.toPlainText():
        return None
    parts: list[str] = []
    plain: list[str] = []
    folded = False
    for lo, hi, fmt, text in _runs(doc, start, end):
        fold = _payload(fmt)
        if fold is None:
            plain.append(text)
            continue
        folded = True
        if plain:
            parts.append("".join(plain))
            plain.clear()
        if display:
            replacement = fold_label(fold.chars)
        else:
            replacement = fold.text
        parts.append(replacement * (hi - lo))
    if not folded:
        return None
    parts.append("".join(plain))
    return "".join(parts)


def _full_range(doc: QTextDocument) -> tuple[int, int]:
    """整篇正文的字符区间（Qt 的 `characterCount()` 把末尾段落分隔符也算进去）。"""
    return 0, doc.characterCount() - 1


def plain_cursor_position(edit: PasteFoldTextEdit, position: int | None = None) -> int:
    """文档光标（Qt UTF-16）→ 完整正文（`toPlainText()`）里的 UTF-16 光标位置。

    折叠对象在文档里只占 1 个 UTF-16 位置，在完整正文里占它那段原文；草稿存的是
    完整正文，光标必须换到同一套坐标里（直接用文档位置会让恢复后的落点漂到标签处）。
    与 `_project` 共用同一条投影实现，不另写一套折叠算法。
    """
    document = edit.document()
    if position is None:
        position = edit.textCursor().position()
    try:
        offset = int(position)
    except (TypeError, ValueError):
        offset = 0
    offset = max(0, min(offset, document.characterCount() - 1))
    projected = _project(document, 0, offset)
    if projected is None:
        return offset
    return len(projected.encode("utf-16-le", errors="surrogatepass")) // 2


def _line_breaks(text: str) -> str:
    return text.replace("\u2029", "\n").replace("\u2028", "\n")


def _selected_text(cursor: QTextCursor) -> str:
    return _line_breaks(cursor.selectedText())


def _mime_for_text(text: str) -> QMimeData:
    # 用 Qt 返回的 C++ 所有权。直接把 Python 创建的 QMimeData 从虚函数传回剪贴板
    # 会引发重复释放。只保留精确的纯文本，避免 Qt 往返归一化换行和不换行空格。
    scratch = QPlainTextEdit()
    scratch.setPlainText(" ")
    scratch.selectAll()
    mime = scratch.createMimeDataFromSelection()
    mime.data("text/plain")  # 先让 Qt 物化惰性 MIME，避免它之后覆盖下行数据。
    mime.setData("text/plain", text.encode("utf-8"))
    for fmt in mime.formats():
        if fmt != "text/plain":
            mime.removeFormat(fmt)
    return mime


class _FoldRenderer(QPyTextObject):
    def intrinsicSize(self, document, pos, fmt):  # noqa: N802
        edit = self.parent()
        metrics = QFontMetricsF(edit.font())
        width = metrics.horizontalAdvance(fold_label(_payload(fmt).chars))
        available = edit.viewport().width() - 2 * document.documentMargin()
        return QSizeF(max(1, min(width, available)), metrics.height())

    def drawObject(self, painter, rect, document, pos, fmt):  # noqa: N802
        edit = self.parent()
        metrics = QFontMetricsF(edit.font())
        label = metrics.elidedText(fold_label(_payload(fmt).chars), Qt.TextElideMode.ElideRight,
                                   int(rect.width()))
        painter.save()
        painter.setFont(edit.font())
        painter.setPen(edit.palette().color(QPalette.ColorRole.Text))
        painter.drawText(rect, Qt.AlignmentFlag.AlignVCenter, label)
        painter.restore()


class PasteFoldTextEdit(QPlainTextEdit):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._fold_seq = 0
        self._texts: dict[bool, tuple[int, str]] = {}  # 显示与否 → (文档 revision, 投影)
        self._fold_renderer = _FoldRenderer(self)
        self.document().documentLayout().registerHandler(_OBJECT, self._fold_renderer)

    def setPlainText(self, text: str) -> None:  # noqa: N802
        # QPlainTextEdit preserves its current character format across replacement.
        # A draft must not inherit the inline object type or expanded-range ownership.
        cursor = self.textCursor()
        cursor.clearSelection()
        self.setTextCursor(cursor)
        self.setCurrentCharFormat(QTextCharFormat())
        super().setPlainText(text)

    def clear(self) -> None:
        self.setPlainText("")

    def text(self) -> str:
        return self.toPlainText()

    def plain_cursor_position(self, position: int | None = None) -> int:
        """光标在完整正文（`toPlainText()`）里的 UTF-16 位置，见模块级同名函数。"""
        return plain_cursor_position(self, position)

    def toPlainText(self) -> str:  # noqa: N802
        """发送和草稿读完整正文。"""
        return self._document_text(display=False)

    def display_text(self) -> str:
        """输入框量高度时使用可见标签。"""
        return self._document_text(display=True)

    def _document_text(self, *, display: bool) -> str:
        # 输入框的 textChanged 处理器每敲一个字就分别读正文与标签（发送键、行高、命令
        # 候选），同一份文档被读三遍。文档 revision 覆盖内容与格式的每一次修改
        # （含撤销/整段替换），所以按它缓存一份投影是精确的，不是"过一会儿再看"。
        document = self.document()
        revision = document.revision()
        cached = self._texts.get(display)
        if cached is not None and cached[0] == revision:
            return cached[1]
        text = _project(document, *_full_range(document), display=display)
        if text is None:
            text = super().toPlainText()
        self._texts[display] = (revision, text)
        return text

    def createMimeDataFromSelection(self) -> QMimeData:  # noqa: N802
        cursor = self.textCursor()
        text = _project(self.document(), cursor.selectionStart(), cursor.selectionEnd())
        return super().createMimeDataFromSelection() if text is None else _mime_for_text(text)

    def insertFromMimeData(self, source) -> None:  # noqa: N802
        text = source.text() if source.hasText() else ""
        if not should_fold(text):
            super().insertFromMimeData(source)
            return
        self._fold_seq += 1
        cursor = self.textCursor()
        self._insert_fold(
            cursor, _Fold(self._fold_seq, len(text), text, text), _owners(cursor.charFormat()))

    def _insert_fold(self, cursor: QTextCursor, fold: _Fold, owners: tuple[int, ...]) -> None:
        fmt = QTextCharFormat()
        fmt.setObjectType(_OBJECT)
        fmt.setProperty(_PAYLOAD, fold)
        if owners:
            fmt.setProperty(_OWNERS, list(owners))
        cursor.insertText(_ATOM, fmt)
        self.setTextCursor(cursor)

    def _object_at(self, pos: int) -> tuple[QTextCursor, _Fold] | None:
        doc = self.document()
        if not 0 <= pos < doc.characterCount() - 1 or doc.characterAt(pos) != _ATOM:
            return None
        cursor = QTextCursor(doc)
        cursor.setPosition(pos)
        cursor.setPosition(pos + 1, _KEEP)
        fold = _payload(cursor.charFormat())
        return (cursor, fold) if fold is not None else None

    def _fold_where(self, ident: int) -> tuple[QTextCursor, _Fold] | None:
        """按身份找回某个折叠对象。"""
        doc = self.document()
        for lo, hi, fmt, _text in _runs(doc, *_full_range(doc)):
            fold = _payload(fmt)
            if fold is not None and fold.ident == ident:
                cursor = QTextCursor(doc)
                cursor.setPosition(lo)
                cursor.setPosition(hi, _KEEP)
                return cursor, fold
        return None

    def _expand(self, cursor: QTextCursor, fold: _Fold, *, keep_caret: bool = False) -> bool:
        start = cursor.selectionStart()
        live = self.textCursor() if keep_caret else None
        cursor.beginEditBlock()
        try:
            if isinstance(fold.content, str):
                fmt = QTextCharFormat()
                fmt.setProperty(_OWNERS, [*_owners(cursor.charFormat()), fold.ident])
                cursor.insertText(fold.content, fmt)
            else:
                cursor.insertFragment(fold.content)
        finally:
            cursor.endEditBlock()
        if live is None:
            self.setTextCursor(cursor)
        else:
            self._restore_caret(live, start, cursor.position() - start - 1)
        return True

    def _restore_caret(self, live: QTextCursor, start: int, shift: int) -> None:
        """把光标按长度差映射回原处：展开只改那一段的长度，不搬家。"""
        def mapped(position: int) -> int:
            return position + shift if position > start else position

        caret, anchor = live.position(), live.anchor()
        live.setPosition(mapped(anchor))
        live.setPosition(mapped(caret), _KEEP)
        self.setTextCursor(live)

    def _caret_fold(self) -> int | None:
        """光标正贴着的折叠对象（左右各看一眼）。普通字符走 `characterAt` 就返回了。"""
        position = self.textCursor().position()
        for candidate in (position - 1, position):
            found = self._object_at(candidate)
            if found is not None:
                return found[1].ident
        return None

    def _guard_fold_edge(self, dispatch, event, *, defer: bool = False) -> None:
        """一次用户输入：落点在标签旁边、且这一下真的往那段里插进了字，就展开那段折叠。

        判据取的是**派发之前的光标位置**，不用 `contentsChange`：输入法上屏时 Qt 会把
        改动报成"整段替换"（实测一次上屏报 `position=0, removed=2, added=7`），那时
        插入与标签的相对位置已经从信号里读不出来了，而光标位置一直是对的。

        还要求派发之后光标仍在同一段：回车会把光标带到下一段，标签留在上一行，那时
        对象已经不在紧邻位置（输入法的组合态也不会贴着它），不必为此弹开一整段正文。
        """
        document = self.document()
        line = document.findBlock(self.textCursor().position()).blockNumber()
        ident = self._caret_fold()
        before = document.characterCount()
        dispatch(event)
        if ident is None or document.characterCount() <= before:
            return
        if document.findBlock(self.textCursor().position()).blockNumber() != line:
            return
        if defer:
            # 输入法可能正拿着这次插入的组合态：推迟一拍，不在它的派发里改文档。
            QTimer.singleShot(0, self, lambda: self._auto_expand(ident))
        else:
            self._auto_expand(ident)

    def _auto_expand(self, ident: int) -> None:
        # 那一拍重按身份定位：期间用户可能又敲了字，位置早就漂了。
        target = self._fold_where(ident)
        if target is not None:
            self._expand(*target, keep_caret=True)

    def _expanded_at(self, pos: int) -> tuple[QTextCursor, tuple[int, ...]] | None:
        doc = self.document()
        runs = list(_runs(doc, *_full_range(doc)))
        for index, (start, end, fmt, _text) in enumerate(runs):
            if start <= pos <= end and _payload(fmt) is None and (owners := _owners(fmt)):
                break
        else:
            return None
        ident = owners[-1]
        for i in range(index - 1, -1, -1):
            lo, hi, preceding, _text = runs[i]
            if hi != start or ident not in _owners(preceding):
                break
            start = lo
        for i in range(index + 1, len(runs)):
            lo, hi, following, _text = runs[i]
            if lo != end or ident not in _owners(following):
                break
            end = hi
        cursor = QTextCursor(doc)
        cursor.setPosition(start)
        cursor.setPosition(end, _KEEP)
        return cursor, owners

    def _collapse(self, cursor: QTextCursor, owners: tuple[int, ...]) -> bool:
        text = _project(cursor.document(), cursor.selectionStart(), cursor.selectionEnd())
        if text is None:
            text = _selected_text(cursor)
        # 正文在这里算过一遍（长度也要它），顺手留在 payload 里：下次投影不必再把这段
        # `QTextDocumentFragment` 重新序列化一次。
        fold = _Fold(owners[-1], len(text), QTextDocumentFragment(cursor), text)
        self._insert_fold(cursor, fold, owners[:-1])
        return True

    def toggle_fold_at_cursor(self) -> bool:
        pos = self.textCursor().position()
        target = self._object_at(pos - 1) or self._object_at(pos)
        if target is not None:
            return self._expand(*target)
        expanded = self._expanded_at(pos)
        return expanded is not None and self._collapse(*expanded)

    def _object_under(self, point) -> tuple[QTextCursor, _Fold] | None:
        pos = self.cursorForPosition(point).position()
        for candidate in (pos - 1, pos):
            target = self._object_at(candidate)
            if target is None:
                continue
            cursor, _fold = target
            start = QTextCursor(cursor)
            start.setPosition(candidate)
            left, right = self.cursorRect(start), self.cursorRect(cursor)
            rect = left.united(right)
            if left.y() == right.y() and rect.contains(point):
                return target
        return None

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if (not self.isReadOnly() and event.button() == Qt.MouseButton.LeftButton
                and not event.modifiers()):
            target = self._object_under(event.position().toPoint())
            if target is not None:
                self._expand(*target)
                event.accept()
                return
        super().mousePressEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        cursor = self.textCursor()
        if not self.isReadOnly() and not event.modifiers() and not cursor.hasSelection():
            pos = cursor.position()
            key = event.key()
            if key == Qt.Key.Key_Escape:
                expanded = self._expanded_at(pos)
                if expanded is not None and self._collapse(*expanded):
                    event.accept()
                    return
            elif key in (Qt.Key.Key_Backspace, Qt.Key.Key_Delete):
                target = self._object_at(pos - 1 if key == Qt.Key.Key_Backspace else pos)
                if target is not None:
                    self._expand(*target)
                    event.accept()
                    return
        if event.modifiers():
            # Ctrl+V / Ctrl+X 这类不是"在标签旁打字"：粘贴出来的标签不许被自己弹开。
            super().keyPressEvent(event)
            return
        self._guard_fold_edge(super().keyPressEvent, event)

    def inputMethodEvent(self, event) -> None:  # noqa: N802
        # 预编辑与上屏都走这里，那正是"标签边上混排"的真实来源。
        self._guard_fold_edge(super().inputMethodEvent, event, defer=True)

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        point = event.pos()
        target = self._object_under(point)
        cursor = self.cursorForPosition(point)
        expanded = self._expanded_at(cursor.position()) if target is None else None
        if self.isReadOnly() or (target is None and expanded is None):
            super().contextMenuEvent(event)
            return
        menu = self.createStandardContextMenu()
        menu.addSeparator()
        action = menu.addAction("展开这段粘贴内容" if target else "收起这段粘贴内容")
        if menu.exec(event.globalPos()) is action:
            if target is not None:
                self._expand(*target)
            elif expanded is not None:
                self._collapse(*expanded)
        menu.deleteLater()
