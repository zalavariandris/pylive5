import code
import io
import sys
from contextlib import redirect_stderr, redirect_stdout

from PySide6.QtCore import Qt
from PySide6.QtGui import QFontDatabase, QKeyEvent, QKeySequence, QTextCursor
from PySide6.QtWidgets import QApplication, QPlainTextEdit, QWidget
from QtScriptEditorAdvanced.components.pygments_syntax_highlighter import PygmentsSyntaxHighlighter

class PythonConsole(QPlainTextEdit):
    def __init__(
        self,
        namespace: dict[str, object] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)

        self._interpreter = code.InteractiveConsole(locals=namespace)

        # We perform edits ourselves to protect previous output.
        self.setReadOnly(True)
        self.setFont(
            QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        )

        self._append(">>> ")
        self._input_start = self.textCursor().position()

        self._highlighter = PygmentsSyntaxHighlighter(self.document(), color_scheme="default")

    def reset(self, namespace: dict[str, object] | None = None) -> None:
        scope: dict[str, object] = {
            "__name__": "__console__",
            "__doc__": None,
        }
        if namespace is not None:
            scope.update(namespace)

        self._interpreter = code.InteractiveConsole(locals=scope)

        self.clear()
        self._append(">>> ")
        self._input_start = self.textCursor().position()

    def _append(self, text: str) -> None:
        cursor = self.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText(text)
        self.setTextCursor(cursor)
        self.ensureCursorVisible()

    def _insert_input(self, text: str) -> None:
        # This first version accepts single-line paste only.
        if "\n" in text or "\r" in text:
            return

        cursor = self.textCursor()
        if cursor.selectionStart() < self._input_start:
            cursor.movePosition(QTextCursor.MoveOperation.End)

        cursor.insertText(text)
        self.setTextCursor(cursor)
        self.ensureCursorVisible()

    def _submit(self) -> None:
        cursor = self.textCursor()
        cursor.setPosition(self._input_start)
        cursor.movePosition(
            QTextCursor.MoveOperation.End,
            QTextCursor.MoveMode.KeepAnchor,
        )
        source = cursor.selectedText()
        self._append("\n")

        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            try:
                more = self._interpreter.push(source)
            except SystemExit:
                self._interpreter.resetbuffer()
                more = False
                print("Close the window to exit.")

        text = output.getvalue()
        self._append(text)
        if text and not text.endswith("\n"):
            self._append("\n")

        self._append("... " if more else ">>> ")
        self._input_start = self.textCursor().position()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()

        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._submit()
            return

        if event.matches(QKeySequence.StandardKey.Paste):
            self._insert_input(QApplication.clipboard().text())
            return

        if key in (Qt.Key.Key_Backspace, Qt.Key.Key_Delete):
            cursor = self.textCursor()

            if cursor.selectionStart() < self._input_start:
                return

            if cursor.hasSelection():
                cursor.removeSelectedText()
            elif key == Qt.Key.Key_Backspace:
                if cursor.position() > self._input_start:
                    cursor.deletePreviousChar()
            else:
                cursor.deleteChar()

            self.setTextCursor(cursor)
            return

        modifiers = event.modifiers()
        shortcut_modifiers = (
            Qt.KeyboardModifier.ControlModifier
            | Qt.KeyboardModifier.AltModifier
            | Qt.KeyboardModifier.MetaModifier
        )

        if event.text() and not (modifiers & shortcut_modifiers):
            self._insert_input(event.text())
            return

        # Qt handles navigation, selection, and copying.
        super().keyPressEvent(event)


if __name__ == "__main__":
    app = QApplication(sys.argv)

    console = PythonConsole(namespace={"app": app})
    console.setWindowTitle("Python console")
    console.resize(700, 400)
    console.show()

    sys.exit(app.exec())