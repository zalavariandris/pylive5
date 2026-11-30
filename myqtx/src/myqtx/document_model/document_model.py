"""Documents, their views, and a reusable single-document window.

Subclass DocumentModel for content, DocumentView for presentation, and
DocumentWindow to supply document_type and createDocumentView(). The caller
supplies QSettings and calls restoreSession() after constructing the window.
"""

from dataclasses import dataclass
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Self

from qtpy.QtCore import QByteArray, QObject, QSettings, QSize
from qtpy.QtGui import QCloseEvent
from qtpy.QtWidgets import QFileDialog, QMenuBar, QMessageBox, QVBoxLayout, QWidget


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
    """Content and file identity, independent of the widgets displaying it."""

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
        if self._path is None:
            raise ValueError("Document has no path; use save_as() first.")
        self.save_as(self._path, force=force)

    def save_as(self, path: str | Path, *, force: bool = False) -> None:
        """Write atomically, checking the last file stamp unless forced.

        The stamp check does not lock out concurrent writers. The file binding
        changes only after a successful write.
        """
        path = Path(path).resolve()
        contents = self.serialize()
        if not force:
            try:
                current_stamp = FileStamp.from_stat(path.stat())
            except FileNotFoundError:
                current_stamp = None
            expected_stamp = self._file_stamp if path == self._path else None
            if current_stamp != expected_stamp:
                raise FileChangedError(f"The file '{path}' has changed externally.")
        stamp = write_bytes_atomic(path, contents)
        self.restore_file_binding(path, stamp)

    def serialize(self) -> bytes:
        raise NotImplementedError

    @classmethod
    def deserialize(cls, contents: bytes) -> Self:
        raise NotImplementedError

    def close(self) -> None:
        """Release resources. Overrides must allow repeated calls."""


class DocumentView(QWidget):
    """A widget bound to a document before it is added to a window.

    Closing a view must not close its document. The window coordinates document
    cleanup, allowing the view to be used independently or with other views.
    """

    def document(self) -> DocumentModel:
        raise NotImplementedError


class DocumentWindow(QWidget):
    """File actions and session persistence for one active document view.

    Subclasses supply a default-constructible document_type and a view factory.
    New/Open replace the active document; explicit Close discards it. This class
    does not implement dirty tracking or Save/Discard/Cancel prompts.
    """

    document_type: type[DocumentModel]
    file_filter: str = "All files (*)"

    def __init__(
        self, *, settings: QSettings, parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings = settings
        self._current_document_view: DocumentView | None = None
        self._closed = False
        self._recent_files: list[str] = settings.value("recentFiles", [], type=list)[:5]

        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._menubar: QMenuBar | None = None
        self._layout.setMenuBar(self.menuBar())

    def createDocumentView(self, document: DocumentModel) -> DocumentView:
        """Return a view bound to document; clean up partial widgets on failure."""
        raise NotImplementedError

    def destroyDocumentView(self, view: DocumentView) -> None:
        """Release view resources without closing its document.

        Overrides can detach bindings, then call super() to schedule deletion.
        """
        view.deleteLater()

    def activeDocument(self) -> DocumentModel | None:
        view = self._current_document_view
        return view.document() if view is not None else None

    def menuBar(self) -> QMenuBar:
        if self._menubar is None:
            self._menubar = QMenuBar(self)
            file_menu = self._menubar.addMenu("File")
            file_menu.addAction("New", "Ctrl+N").triggered.connect(self.newDocument)
            file_menu.addSeparator()
            file_menu.addAction("Open...", "Ctrl+O").triggered.connect(
                lambda: self.openDocument()
            )
            self._open_recent_menu = file_menu.addMenu("Open Recent")
            self._open_recent_menu.aboutToShow.connect(self.__populate_recent_files_menu)
            self.__populate_recent_files_menu()
            file_menu.addSeparator()
            file_menu.addAction("Save", "Ctrl+S").triggered.connect(self.saveDocument)
            file_menu.addAction("Save As", "Ctrl+Shift+S").triggered.connect(
                self.saveDocumentAs
            )
            file_menu.addSeparator()
            file_menu.addAction("Close", "Ctrl+W").triggered.connect(self.closeDocument)
        return self._menubar

    def sizeHint(self) -> QSize:
        return QSize(800, 600)

    def newDocument(self) -> bool:
        document: DocumentModel | None = None
        try:
            document = self.document_type()
            view = self.createDocumentView(document)
        except Exception as error:
            if document is not None:
                document.close()
                document.deleteLater()
            QMessageBox.warning(self, "Could not create document", str(error))
            return False

        if not self.closeDocument():
            self.destroyDocumentView(view)
            document.close()
            document.deleteLater()
            return False

        document.setParent(self)
        self._layout.addWidget(view)
        self._current_document_view = view
        self._closed = False
        return True

    def openDocument(self, path: str | Path | None = None) -> bool:
        if path is None:
            path, _ = QFileDialog.getOpenFileName(
                self, "Open Document", "", self.file_filter
            )
        if not path:
            return False

        document: DocumentModel | None = None
        try:
            document = self.document_type.open(path)
            view = self.createDocumentView(document)
        except Exception as error:
            if document is not None:
                document.close()
                document.deleteLater()
            QMessageBox.warning(self, "Could not open document", str(error))
            return False

        if not self.closeDocument():
            self.destroyDocumentView(view)
            document.close()
            document.deleteLater()
            return False

        document.setParent(self)
        self._layout.addWidget(view)
        self._current_document_view = view
        self._closed = False
        self.__rememberFile(document.path)
        self.__populate_recent_files_menu()
        return True

    def closeDocument(self) -> bool:
        view = self._current_document_view
        if view is None:
            return True
        document = view.document()
        if not view.close():
            return False

        self._current_document_view = None
        self._layout.removeWidget(view)
        self.destroyDocumentView(view)
        document.close()
        document.deleteLater()
        return True

    def saveDocument(self) -> bool:
        model = self.activeDocument()
        if model is None:
            return False
        if model.path is None:
            return self.saveDocumentAs()
        path = model.path

        try:
            try:
                model.save()
            except FileChangedError as error:
                answer = QMessageBox.question(
                    self, "File changed externally",
                    f"{error}\n\nOverwrite it with this document?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if (
                    answer != QMessageBox.StandardButton.Yes
                    or self.activeDocument() is not model
                    or model.path != path
                ):
                    return False
                model.save(force=True)
        except Exception as error:
            QMessageBox.warning(self, "Could not save document", str(error))
            return False

        self.__rememberFile(model.path)
        self.__populate_recent_files_menu()
        return True

    def saveDocumentAs(self) -> bool:
        model = self.activeDocument()
        if model is None:
            return False
        path, _ = QFileDialog.getSaveFileName(
            self, "Save Document As",
            str(model.path) if model.path is not None else "", self.file_filter,
        )
        if not path or self.activeDocument() is not model:
            return False

        try:
            # The file dialog confirms replacement of an existing file.
            model.save_as(path, force=True)
        except Exception as error:
            QMessageBox.warning(self, "Could not save document", str(error))
            return False
        self.__rememberFile(model.path)
        self.__populate_recent_files_menu()
        return True

    def __rememberFile(self, path: Path | None) -> None:
        if path is None:
            return
        filename = str(path.resolve())
        path_key = os.path.normcase(filename)
        previous = [
            existing for existing in self._recent_files
            if os.path.normcase(existing) != path_key
        ]
        self._recent_files = [filename, *previous][:5]
        self._settings.setValue("recentFiles", self._recent_files)
        self._settings.sync()

    def __populate_recent_files_menu(self) -> None:
        self._open_recent_menu.clear()
        self._open_recent_menu.setEnabled(bool(self._recent_files))
        for filename in self._recent_files:
            action = self._open_recent_menu.addAction(filename)
            action.triggered.connect(
                lambda checked=False, path=filename: self.openDocument(path)
            )

    def storeSession(self) -> None:
        model = self.activeDocument()
        # Serialize first so a failed serialization leaves the old session intact.
        contents = QByteArray(model.serialize()) if model is not None else None
        self._settings.remove("session")
        if model is not None:
            self._settings.setValue("session/version", 1)
            self._settings.setValue("session/contents", contents)
            self._settings.setValue(
                "session/path", str(model.path) if model.path is not None else ""
            )
            stamp = model.file_stamp
            if stamp is not None:
                # Preserve nanosecond precision across settings backends.
                self._settings.setValue("session/mtime_ns", str(stamp.st_mtime_ns))
                self._settings.setValue("session/size", str(stamp.st_size))
        self._settings.sync()
        if self._settings.status() != QSettings.Status.NoError:
            raise OSError("Could not store session settings.")

    def restoreSession(self) -> bool:
        """Restore content and its file baseline without reopening the source file."""
        document: DocumentModel | None = None
        try:
            contents = self._settings.value("session/contents")
            if contents is None:
                return False
            version = self._settings.value("session/version", 0, type=int)
            if version != 1 or not isinstance(contents, QByteArray):
                raise ValueError("Unsupported session format.")

            filename = self._settings.value("session/path", "", type=str)
            path = Path(filename).resolve() if filename else None
            mtime = self._settings.value("session/mtime_ns", "", type=str)
            size = self._settings.value("session/size", "", type=str)
            stamp = None
            if mtime or size:
                if path is None or not mtime or not size:
                    raise ValueError("Incomplete session file stamp.")
                stamp = FileStamp(int(mtime), int(size))
                if stamp.st_size < 0:
                    raise ValueError("Invalid session file size.")

            document = self.document_type.deserialize(bytes(contents))
            document.restore_file_binding(path, stamp)
            view = self.createDocumentView(document)
        except Exception as error:
            if document is not None:
                document.close()
                document.deleteLater()
            QMessageBox.warning(self, "Could not restore session", str(error))
            return False

        if not self.closeDocument():
            self.destroyDocumentView(view)
            document.close()
            document.deleteLater()
            return False

        document.setParent(self)
        self._layout.addWidget(view)
        self._current_document_view = view
        self._closed = False
        return True

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._closed:
            event.accept()
            return
        try:
            self.storeSession()
        except Exception as error:
            QMessageBox.warning(self, "Could not store session", str(error))
            event.ignore()
            return
        if not self.closeDocument():
            event.ignore()
            return
        self._closed = True
        event.accept()
