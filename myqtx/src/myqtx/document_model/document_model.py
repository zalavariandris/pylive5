"""
Usage:

class MyDocument(DocumentModel):
    def __init__(self, text: str = "") -> None:
        super().__init__()
        self.text = text

    def serialize(self) -> bytes:
        return json.dumps({"text": self.text}).encode("utf-8")  # JSON, for DocumentSession

    @classmethod
    def deserialize(cls, contents: bytes) -> Self:
        return cls(json.loads(contents)["text"])


class MyWindow(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent=parent)

        # actions
        self.file_actions = DocumentActions(MyDocument, self)
        self.file_actions.documentOpened.connect(self.set_document)
        self.file_actions.errorOccurred.connect(print)
        self.addActions([
            self.file_actions.open_action,
            self.file_actions.save_action,
            self.file_actions.save_as_action,
        ])
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.ActionsContextMenu)

        # session
        self.session = DocumentSession(MyDocument, "session.json")
        self.set_document(self.session.restore() or MyDocument())

    def set_document(self, document: MyDocument) -> None:
        self.document = document
        self.file_actions.setDocument(document)
        # update your widgets from the document here

    def closeEvent(self, event: QCloseEvent) -> None:
        self.session.save(self.document)
        super().closeEvent(event)

"""
from dataclasses import dataclass
import os
from tempfile import NamedTemporaryFile
import json
from qtpy.QtCore import QObject
from pathlib import Path
from typing import Self

from qtpy.QtCore import QObject
from qtpy.QtCore import QSettings
from qtpy.QtCore import Signal, Slot
from qtpy.QtGui import QAction
from qtpy.QtWidgets import QFileDialog, QWidget

from qtpy.QtWidgets import QMenu, QMessageBox


class FileChangedError(RuntimeError):
    """The destination differs from the last opened or saved version."""


@dataclass(frozen=True)
class FileStamp:
    st_mtime_ns: int
    st_size: int

    @classmethod
    def from_stat(cls, stat: os.stat_result) -> Self:
        return cls(stat.st_mtime_ns, stat.st_size)


def write_bytes_atomic(path: Path, contents: bytes) -> FileStamp:
    """Replace a file only after its complete contents have been written."""
    temporary_path: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="wb", dir=path.parent, prefix=f".{path.name}.",
            suffix=".tmp", delete=False,
        ) as stream:
            temporary_path = Path(stream.name)
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
            stamp = FileStamp.from_stat(os.fstat(stream.fileno()))
        temporary_path.replace(path)
        return stamp
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


class DocumentModel(QObject):
    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._path: Path | None = None
        self._file_stamp: FileStamp | None = None

    @property
    def path(self) -> Path | None:
        return self._path

    @property
    def file_stamp(self) -> FileStamp | None:
        return self._file_stamp

    def restore_file_binding(self, path: Path | None, stamp: FileStamp | None) -> None:
        """Restore the remembered baseline without reading today's file."""
        self._path = path.resolve() if path is not None else None
        self._file_stamp = stamp if path is not None else None

    @classmethod
    def open(cls, path: str | Path) -> Self:
        path = Path(path).resolve()
        with path.open("rb") as stream:
            contents = stream.read()
            stamp = FileStamp.from_stat(os.fstat(stream.fileno()))
        document = cls.deserialize(contents)
        document.restore_file_binding(path, stamp)
        return document

    def save(self, *, force: bool = False) -> None:
        """raises value error if the document has no path."""
        if self._path is None:
            raise ValueError("Document has no path; use save_as() first.")

        self.save_as(self._path, force=force)

    def save_as(self, path: str | Path, *, force: bool = False) -> None:
        """Write the document, requiring force if the file's stamp has changed.

        Compare stamps before writing. This does not lock the file
        against concurrent writers. Update the path and baseline only on success.
        """
        path = Path(path).resolve()
        contents = self.serialize()
        if not force:
            try:
                current_stamp = FileStamp.from_stat(path.stat())
            except:
                current_stamp = None
            expected_stamp = self._file_stamp if path == self._path else None
            if current_stamp != expected_stamp:
                raise FileChangedError(
                    f"The file '{path}' has changed externally."
                )
        written_stamp = write_bytes_atomic(path, contents)
        self.restore_file_binding(path, written_stamp)

    def serialize(self) -> bytes:
        """Encode this document's content."""
        raise NotImplementedError

    @classmethod
    def deserialize(cls, contents: bytes) -> Self:
        """Decode content and construct a new document."""
        raise NotImplementedError


class DocumentSession[DocumentT: DocumentModel]:
    """Store a JSON document and its file binding between app launches."""

    def __init__(self, document_type: type[DocumentT], path: str | Path) -> None:
        self._document_type = document_type
        self._path = Path(path)

    def save(self, document: DocumentT) -> None:
        stamp = document.file_stamp
        session = {
            "session_version": 1,
            "document": json.loads(document.serialize()),
            "file_path": str(document.path) if document.path is not None else None,
            "file_stamp": {
                "mtime_ns": stamp.st_mtime_ns,
                "size": stamp.st_size,
            } if stamp is not None else None,
        }
        contents = json.dumps(session, indent=2, ensure_ascii=False).encode("utf-8")
        self._path.parent.mkdir(parents=True, exist_ok=True)
        write_bytes_atomic(self._path, contents)

    def restore(self) -> DocumentT | None:
        """Return the saved document, or None if no session file exists."""
        try:
            contents = self._path.read_bytes()
        except FileNotFoundError:
            return None

        session = json.loads(contents)
        if (
            not isinstance(session, dict)
            or type(session.get("session_version")) is not int
            or session["session_version"] != 1
        ):
            raise ValueError("Unsupported session format.")
        file_path = session.get("file_path")
        if file_path is not None and (not isinstance(file_path, str) or not file_path):
            raise ValueError("Invalid session document path.")
        path = Path(file_path).resolve() if file_path is not None else None

        stamp_data = session.get("file_stamp")
        stamp = None
        if stamp_data is not None:
            if (
                path is None or not isinstance(stamp_data, dict)
                or type(stamp_data.get("mtime_ns")) is not int
                or type(stamp_data.get("size")) is not int
                or stamp_data["size"] < 0
            ):
                raise ValueError("Invalid session file stamp.")
            stamp = FileStamp(stamp_data["mtime_ns"], stamp_data["size"])

        document = self._document_type.deserialize(
            json.dumps(session["document"]).encode("utf-8"),
        )
        document.restore_file_binding(path, stamp)
        return document


class DocumentActions(QObject):
    """File actions for a document, with dialogs parented to the host widget.

    The host handles documentOpened to display the new document and retire the
    previous one. Binding a document here does not close or take ownership of it.
    Optional application settings persist the five most recently opened/saved files.
    """

    documentOpened = Signal(object)  # DocumentModel
    documentSaved = Signal(object)  # DocumentModel
    errorOccurred = Signal(str)

    def __init__(
        self,
        document_type: type[DocumentModel],
        parent: QWidget | None = None,
        *,
        file_filter: str = "All Files (*)",
        settings: QSettings | None = None,
    ) -> None:
        super().__init__(parent)
        self._document_type = document_type
        self._dialog_parent = parent
        self._file_filter = file_filter
        self._settings = settings
        self._recent_files: list[str] = (
            settings.value("recentFiles", [], type=list)[:5]
            if settings is not None else []
        )
        self._document: DocumentModel | None = None

        self.open_action = QAction("Open...", self)
        self.open_recent_menu = QMenu("Open Recent", parent)
        self.open_recent_menu.aboutToShow.connect(self._populate_recent_files_menu)
        self._populate_recent_files_menu()
        self.save_action = QAction("Save", self)
        self.save_as_action = QAction("Save As...", self)
        self.open_action.triggered.connect(self.open)
        self.save_action.triggered.connect(self.save)
        self.save_as_action.triggered.connect(self.save_as)
        self.setDocument(None)

    def document(self) -> DocumentModel | None:
        return self._document

    def setDocument(self, document: DocumentModel | None) -> None:
        if document is not None and not isinstance(document, self._document_type):
            raise TypeError(f"Expected {self._document_type.__name__} or None")
        self._document = document
        self.save_action.setEnabled(document is not None)
        self.save_as_action.setEnabled(document is not None)

    @Slot()
    def open(self) -> bool:
        filename, _ = QFileDialog.getOpenFileName(
            self._dialog_parent, "Open", "", self._file_filter,
        )
        if not filename:
            return False
        return self.open_file(filename)

    def open_file(self, path: str | Path) -> bool:
        """Open a chosen path through the same flow as the file dialog."""
        try:
            document = self._document_type.open(path)
        except Exception as exc:
            self.errorOccurred.emit(f"Could not open file: {exc}")
            return False
        self.setDocument(document)
        self._remember_file(document.path)
        self.documentOpened.emit(document)
        return True

    def _remember_file(self, path: Path | None) -> None:
        if path is None:
            return
        filename = str(path.resolve())
        path_key = os.path.normcase(filename)
        previous = [
            existing for existing in self._recent_files
            if os.path.normcase(existing) != path_key
        ]
        self._recent_files = [filename, *previous][:5]
        self.open_recent_menu.setEnabled(True)
        if self._settings is not None:
            self._settings.setValue("recentFiles", self._recent_files)
            self._settings.sync()

    def _populate_recent_files_menu(self) -> None:
        self.open_recent_menu.clear()
        self.open_recent_menu.setEnabled(bool(self._recent_files))
        for filename in self._recent_files:
            action = self.open_recent_menu.addAction(filename)
            action.triggered.connect(
                lambda checked=False, path=filename: self.open_file(path)
            )

    @Slot()
    def save(self) -> bool:
        document = self._document
        if document is None:
            return False
        if document.path is None:
            return self.save_as()
        try:
            try:
                document.save()
            except FileChangedError as exc:
                answer = QMessageBox.question(
                    self._dialog_parent,
                    "File changed externally",
                    f"{exc}\n\nOverwrite it with this document?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if answer != QMessageBox.StandardButton.Yes or self._document is not document:
                    return False
                document.save(force=True)
        except Exception as exc:
            self.errorOccurred.emit(f"Could not save file: {exc}")
            return False
        self._remember_file(document.path)
        self.documentSaved.emit(document)
        return True

    @Slot()
    def save_as(self) -> bool:
        document = self._document
        if document is None:
            return False
        filename, _ = QFileDialog.getSaveFileName(
            self._dialog_parent, "Save As",
            str(document.path) if document.path is not None else "",
            self._file_filter,
        )
        # A modal dialog can process events that switch the active document.
        if not filename or self._document is not document:
            return False
        try:
            # The save dialog confirms replacement of an existing destination.
            document.save_as(filename, force=True)
        except Exception as exc:
            self.errorOccurred.emit(f"Could not save file: {exc}")
            return False
        self._remember_file(document.path)
        self.documentSaved.emit(document)
        return True


if __name__ == "__main__":
    """A minimal text editor built on DocumentModel, DocumentActions and DocumentSession."""

    import json
    import sys
    from pathlib import Path
    from typing import Self

    from qtpy.QtCore import QObject, QSettings, QSignalBlocker, QStandardPaths, Slot
    from qtpy.QtGui import QCloseEvent, QKeySequence
    from qtpy.QtWidgets import QApplication, QMainWindow, QMessageBox, QPlainTextEdit, QWidget

    # Adjust to the name of your module.
    # from documents import DocumentActions, DocumentModel, DocumentSession


    class MyDocument(DocumentModel):
        def __init__(self, text: str = "", parent: QObject | None = None) -> None:
            super().__init__(parent)
            self.text = text

        def serialize(self) -> bytes:
            # Must be valid JSON, because DocumentSession embeds it in its own JSON.
            return json.dumps({"text": self.text}, ensure_ascii=False).encode("utf-8")

        @classmethod
        def deserialize(cls, contents: bytes) -> Self:
            data = json.loads(contents)
            if not isinstance(data, dict) or not isinstance(data.get("text"), str):
                raise ValueError("Not a MyDocument file.")
            return cls(data["text"])


    class MyWindow(QMainWindow):
        def __init__(self, parent: QWidget | None = None) -> None:
            super().__init__(parent)

            self._editor = QPlainTextEdit(self)
            self.setCentralWidget(self._editor)

            # File actions, with recent files persisted in QSettings.
            self._file_actions = DocumentActions(
                MyDocument,
                self,
                file_filter="My Documents (*.mydoc);;All Files (*)",
                settings=QSettings(),
            )
            self._file_actions.documentOpened.connect(self._set_document)
            self._file_actions.documentSaved.connect(self._update_title)
            self._file_actions.errorOccurred.connect(self._show_error)

            self._file_actions.open_action.setShortcut(QKeySequence.StandardKey.Open)
            self._file_actions.save_action.setShortcut(QKeySequence.StandardKey.Save)
            self._file_actions.save_as_action.setShortcut(QKeySequence.StandardKey.SaveAs)

            menu = self.menuBar().addMenu("&File")
            menu.addAction(self._file_actions.open_action)
            menu.addMenu(self._file_actions.open_recent_menu)
            menu.addSeparator()
            menu.addAction(self._file_actions.save_action)
            menu.addAction(self._file_actions.save_as_action)

            # Restore the last session, or start with an empty document.
            data_dir = Path(QStandardPaths.writableLocation(
                QStandardPaths.StandardLocation.AppDataLocation
            ))
            self._session = DocumentSession(MyDocument, data_dir / "session.json")

            try:
                document = self._session.restore()
            except Exception as exc:
                self._show_error(f"Could not restore the last session: {exc}")
                document = None

            self._document: MyDocument | None = None
            self._set_document(document or MyDocument())
            self._editor.textChanged.connect(self._on_text_changed)

        @Slot(object)
        def _set_document(self, document: MyDocument) -> None:
            """Display a document and retire the previous one."""
            previous = self._document
            document.setParent(self)
            self._document = document
            self._file_actions.setDocument(document)

            with QSignalBlocker(self._editor):
                self._editor.setPlainText(document.text)
            self._update_title()

            if previous is not None and previous is not document:
                previous.deleteLater()

        @Slot()
        def _on_text_changed(self) -> None:
            self._document.text = self._editor.toPlainText()

        @Slot()
        def _update_title(self) -> None:
            path = self._document.path
            self.setWindowTitle(path.name if path is not None else "Untitled")

        @Slot(str)
        def _show_error(self, message: str) -> None:
            QMessageBox.warning(self, "Error", message)

        def closeEvent(self, event: QCloseEvent) -> None:
            # Keeps the content, file path and file stamp for the next launch.
            # It does not write to the document's own file.
            try:
                self._session.save(self._document)
            except Exception as exc:
                self._show_error(f"Could not save the session: {exc}")
                event.ignore()
                return
            super().closeEvent(event)



    app = QApplication(sys.argv)
    # These determine where QSettings and the session file are stored.
    app.setOrganizationName("Example")
    app.setApplicationName("DocumentExample")

    window = MyWindow()
    window.resize(800, 600)
    window.show()
    sys.exit(app.exec())