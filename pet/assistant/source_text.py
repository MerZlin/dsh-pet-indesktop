from PySide6.QtCore import QMimeData
from PySide6.QtWidgets import QTextEdit


class SourceTextEdit(QTextEdit):
    """Copy from source text, not Qt's normalized document or its visual lines."""

    source = ""

    def set_source(self, text: str, *, display: str | None = None) -> bool:
        self.source = text
        if display is not None and self.toPlainText() == display:
            return False
        self.setPlainText(text if display is None else display)
        return True

    def createMimeDataFromSelection(self):  # noqa: N802 - Qt API
        mime = QMimeData()
        cursor = self.textCursor()
        start, end = cursor.selectionStart(), cursor.selectionEnd()
        if start == 0 and end == self.document().characterCount() - 1:
            mime.setText(self.source)
        elif start != end:
            # Qt positions count UTF-16 units and give CRLF just one position.
            position = before_start = before_end = 0
            for part in self.source.split("\r\n")[:-1]:
                position += len(part.encode("utf-16-le", errors="surrogatepass")) // 2
                if position >= end:
                    break
                before_start += position < start
                before_end += 1
                position += 1
            source = self.source.encode("utf-16-le", errors="surrogatepass")
            selected = source[2 * (start + before_start):2 * (end + before_end)]
            mime.setText(selected.decode("utf-16-le", errors="replace"))
        return mime
