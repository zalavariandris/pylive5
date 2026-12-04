"""A document window with generic models and per-document file identity."""

from collections.abc import Iterable
from dataclasses import dataclass
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Generic, Self, TypeVar

from qtpy.QtCore import QByteArray, QObject, QSettings, QSize, Qt
from qtpy.QtGui import QAction, QCloseEvent
from qtpy.QtWidgets import (
    QFileDialog, QLabel, QMenuBar, QMessageBox, QPushButton, QSizePolicy, QStackedWidget,
    QToolButton, QVBoxLayout, QWidget,
)

from myqtx.abstractqobjectmeta import AbstractQObjectMeta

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


DocumentT = TypeVar("DocumentT")


@dataclass(eq=False)
class DocumentEntry(Generic[DocumentT]):
    """An open document, its view, and its file identity."""

    model: DocumentT
    view: QWidget
    path: Path | None = None
    file_stamp: FileStamp | None = None

from abc import abstractmethod




class PlaceholderWidget(QWidget):
    """Display shared menu actions as a centered column of buttons."""

    def __init__(
        self, parent: QWidget | None = None, *, actions: Iterable[QAction] = (),
    ) -> None:
        super().__init__(parent)

        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.setSpacing(8)

    def add_button(self, action: QAction) -> None:
        if action.isSeparator():
            return
        button = QToolButton(self)
        button.setDefaultAction(action)
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        # button.setMinimumWidth(180)
        button.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        if menu := action.menu():
            button.setMenu(menu)
            button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.layout().addWidget(button)

from qtpy.QtGui import QShowEvent

from qtframelesskit import FramelessMainWindow, WindowCornerPreference, FramelessWidget, FramelessWidget

class AbstractDocumentWindow(QWidget, Generic[DocumentT], metaclass=AbstractQObjectMeta):
    """File actions and session persistence for one active document.

    Subclasses create, serialize, and destroy models through hooks.
    Models need not inherit from QObject. Each entry groups a model, its view,
    and its file identity; None denotes no active entry. The placeholder is
    displayed whenever no document is open.
    """

    file_filter: str = "All files (*)"

    def __init__(
        self, 
        settings: QSettings,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)

        self._restore_session_pending: bool = True
        self._settings = settings

        self._active_document: DocumentEntry[DocumentT] | None = None

        self._closed = False
        self._recent_files: list[str] = settings.value("recentFiles", [], type=list)[:5]

        self._menubar = QMenuBar(self)
        self._setup_menu()

        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(0, 0, 0, 0)
        
        main_layout.setMenuBar(self._menubar)
        
        self._content_layout = QStackedWidget(self)
        main_layout.addWidget(self._content_layout)
        

        # add home screen

        buttons_layout = QVBoxLayout(self)
        buttons_layout.setContentsMargins(0, 0, 0, 0)
        buttons_layout.setMenuBar(self._menubar)

        self._placeholder = QWidget(self)
        placeholder_layout = QVBoxLayout()
        self._placeholder.setLayout(placeholder_layout)
        placeholder_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        for actions in [self._new_action, self._open_action]:
            btn = QPushButton(actions.text(), self)
            btn.clicked.connect(actions.trigger)
            placeholder_layout.addWidget(btn)

        for recent_file in self._recent_files:
            btn = QPushButton(recent_file, self)
            btn.clicked.connect(lambda checked, f=recent_file: self.openDocument(Path(f)))
            placeholder_layout.addWidget(btn)
        placeholder_layout.addSpacing(48)

        self._content_layout.addWidget(self._placeholder)

        self._update_window_title()
        self.adjustSize() # needed for correct initial window placement

    def showEvent(self, event: QShowEvent) -> None:
        handle = self.windowHandle()
        if handle is not None:
            handle.setFlag(Qt.WindowType.CustomizeWindowHint, True)
            handle.setFlag(Qt.WindowType.WindowTitleHint, False)
        super().showEvent(event)

        if not self._restore_session_pending:
            return

        self._restore_session_pending = False
        if self._active_document is None:
            self.restoreSession()

    def _update_window_title(self) -> None:
        return
        app_name = self._settings.applicationName()
        entry = self._active_document
        if entry is None:
            self.setWindowTitle(app_name)
        else:
            name = entry.path.name if entry.path is not None else "Untitled"
            self.setWindowTitle(f"{name} - {app_name}")

    @abstractmethod
    def deserializeDocumentModel(self, data: bytes | None) -> DocumentT:
        """Create a model; None requests a new, empty document."""
        raise NotImplementedError()

    @abstractmethod
    def createDocumentView(self, document: DocumentT) -> QWidget:
        """Return a view bound to document; clean up partial widgets on failure."""
        raise NotImplementedError

    @abstractmethod
    def serializeDocumentModel(self, document: DocumentT) -> bytes:
        raise NotImplementedError()

    @abstractmethod
    def destroyDocumentModel(self, document: DocumentT) -> None:
        raise NotImplementedError()

    @abstractmethod
    def destroyDocumentView(self, view: QWidget) -> None:
        """Release view resources without closing its document.

        Overrides can detach bindings, then call super() to schedule deletion.
        """
        raise NotImplementedError()

    def activeDocument(self) -> DocumentEntry[DocumentT] | None:
        return self._active_document

    def menuBar(self) -> QMenuBar:
        return self._menubar

    def _setup_menu(self) -> None:
        self._file_menu = self._menubar.addMenu("File")
        file_menu = self._file_menu

        self._new_action = file_menu.addAction("New", "Ctrl+N")
        self._new_action.triggered.connect(self.newDocument)

        file_menu.addSeparator()

        self._open_action = file_menu.addAction("Open...", "Ctrl+O")
        self._open_action.triggered.connect(lambda: self.openDocument())

        self._open_recent_menu = file_menu.addMenu("Open Recent")
        self._open_recent_menu.aboutToShow.connect(self._populate_recent_files_menu)
        self._populate_recent_files_menu()

        file_menu.addSeparator()
        file_menu.addAction("Save", "Ctrl+S").triggered.connect(self.saveDocument)
        file_menu.addAction("Save As", "Ctrl+Shift+S").triggered.connect(
            self.saveDocumentAs
        )

        file_menu.addSeparator()
        file_menu.addAction("Close", "Ctrl+W").triggered.connect(self.closeDocument)

    def sizeHint(self) -> QSize:
        return QSize(800, 600)

    def _create_entry(
        self,
        contents: bytes | None,
        path: Path | None = None,
        file_stamp: FileStamp | None = None,
    ) -> DocumentEntry[DocumentT]:
        model = self.deserializeDocumentModel(contents)
        try:
            view = self.createDocumentView(model)
        except Exception:
            self.destroyDocumentModel(model)
            raise
        return DocumentEntry(model, view, path, file_stamp)

    def _destroy_entry(self, entry: DocumentEntry[DocumentT]) -> None:
        try:
            self.destroyDocumentView(entry.view)
        finally:
            self.destroyDocumentModel(entry.model)

    def _replace_document(self, entry: DocumentEntry[DocumentT]) -> bool:
        """Adopt a prepared entry only if the current document can close."""
        if not self.closeDocument():
            self._destroy_entry(entry)
            return False
        self._content_layout.addWidget(entry.view)
        self._active_document = entry
        self._closed = False
        self._content_layout.setCurrentWidget(entry.view)
        self._update_window_title()
        return True

    def newDocument(self) -> bool:
        try:
            entry = self._create_entry(None)
        except Exception as error:
            QMessageBox.warning(self, "Could not create document", str(error))
            import traceback
            traceback.print_exc()
            return False
        return self._replace_document(entry)

    def openDocument(self, path: str | Path | None = None) -> bool:
        if path is None:
            path, _ = QFileDialog.getOpenFileName(
                self, "Open Document", "", self.file_filter
            )
        if not path:
            return False

        try:
            path = Path(path).resolve()
            with path.open("rb") as stream:
                contents = stream.read()
                stamp = FileStamp.from_stat(os.fstat(stream.fileno()))
            entry = self._create_entry(contents, path, stamp)
        except Exception as error:
            QMessageBox.warning(self, "Could not open document", str(error))
            import traceback
            traceback.print_exc()
            return False

        if not self._replace_document(entry):
            return False
        self._remember_file(path)
        self._populate_recent_files_menu()
        return True

    def closeDocument(self) -> bool:
        entry = self._active_document
        self._update_window_title()

        if entry is None:
            return True
        
        if not entry.view.close():
            return False

        self._active_document = None
        self._content_layout.setCurrentWidget(self._placeholder)
        self._content_layout.removeWidget(entry.view)
        self._destroy_entry(entry)

        return True

    def _save_entry(self, entry: DocumentEntry[DocumentT], path: Path) -> bool:
        try:
            contents = self.serializeDocumentModel(entry.model)
            stamp = write_bytes_atomic(path, contents)
        except Exception as error:
            QMessageBox.warning(self, "Could not save document", str(error))
            return False

        # A failed write must leave this entry's file identity unchanged.
        entry.path = path
        entry.file_stamp = stamp
        self._update_window_title()
        self._remember_file(path)
        self._populate_recent_files_menu()
        return True

    def saveDocument(self) -> bool:
        entry = self._active_document
        if entry is None:
            return False
        path = entry.path
        if path is None:
            return self.saveDocumentAs()

        try:
            try:
                current_stamp = FileStamp.from_stat(path.stat())
            except FileNotFoundError:
                current_stamp = None

            if current_stamp != entry.file_stamp:
                answer = QMessageBox.question(
                    self,
                    "File changed externally",
                    f"The file '{path}' has changed or been removed.\n\n"
                    "Overwrite it with this document?",
                    QMessageBox.StandardButton.Yes
                    | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if answer != QMessageBox.StandardButton.Yes:
                    return False

                # Modal dialogs process events; the active entry may change.
                if self._active_document is not entry or entry.path != path:
                    return False
        except Exception as error:
            QMessageBox.warning(self, "Could not save document", str(error))
            return False

        return self._save_entry(entry, path)

    def saveDocumentAs(self) -> bool:
        entry = self._active_document
        if entry is None:
            return False
        current_path = entry.path
        filename, _ = QFileDialog.getSaveFileName(
            self,
            "Save Document As",
            str(current_path) if current_path is not None else "",
            self.file_filter,
        )
        if not filename:
            return False
        if self._active_document is not entry or entry.path != current_path:
            return False

        try:
            path = Path(filename).resolve()
        except Exception as error:
            QMessageBox.warning(self, "Could not save document", str(error))
            return False

        # The file dialog already confirms replacing an existing file.
        return self._save_entry(entry, path)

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
        self._settings.setValue("recentFiles", self._recent_files)
        self._settings.sync()

    def _populate_recent_files_menu(self) -> None:
        self._open_recent_menu.clear()
        self._open_recent_menu.setEnabled(bool(self._recent_files))
        for filename in self._recent_files:
            action = self._open_recent_menu.addAction(filename)
            action.triggered.connect(
                lambda checked=False, path=filename: self.openDocument(path)
            )

    def storeSession(self) -> None:
        entry = self._active_document
        # Serialize before replacing the previous session.
        contents = (
            QByteArray(self.serializeDocumentModel(entry.model))
            if entry is not None else None
        )

        self._settings.remove("session")
        if entry is not None:
            self._settings.setValue("session/version", 1)
            self._settings.setValue("session/contents", contents)
            self._settings.setValue(
                "session/path", str(entry.path) if entry.path is not None else ""
            )
            if entry.path is not None and entry.file_stamp is not None:
                self._settings.setValue(
                    "session/mtime_ns", str(entry.file_stamp.st_mtime_ns)
                )
                self._settings.setValue("session/size", str(entry.file_stamp.st_size))

        self._settings.sync()
        if self._settings.status() != QSettings.Status.NoError:
            raise OSError("Could not store session settings.")

    def restoreSession(self) -> bool:
        """Restore content and its saved file baseline without reopening it."""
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

            stamp: FileStamp | None = None
            if mtime or size:
                if path is None or not mtime or not size:
                    raise ValueError("Incomplete session file stamp.")
                stamp = FileStamp(int(mtime), int(size))
                if stamp.st_size < 0:
                    raise ValueError("Invalid session file size.")

            entry = self._create_entry(bytes(contents), path, stamp)
        except Exception as error:
            import traceback
            traceback.print_exc()
            QMessageBox.warning(self, "Could not restore session", str(error))
            return False

        return self._replace_document(entry)

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._closed:
            event.accept()
            return
        try:
            self.storeSession()
        except Exception as error:
            import traceback
            traceback.print_exc()
            QMessageBox.warning(self, "Could not store session", str(error))
            event.ignore()
            return
        if not self.closeDocument():
            event.ignore()
            return
        self._closed = True
        event.accept()


from qtframelesskit import TitleBar
from qtframelesskit.core.frameless_mixin import FramelessWindowMixin
from PySide6.QtCore import QCoreApplication, QFileInfo
from PySide6.QtWidgets import QFileIconProvider
from qtpy.QtWidgets import QStyle
class AbstractFramelessDocumentWindow(
    FramelessWindowMixin,
    AbstractDocumentWindow[DocumentT],
):
    """Document window using qtframelesskit's title bar and frame handling."""

    def __init__(
        self,
        settings: QSettings,
        parent: QWidget | None = None,
    ) -> None:
        # The inherited constructor may call setWindowTitle().
        self._titleBar: TitleBar | None = None
        super().__init__(settings, parent)

        # Initialize qtframelesskit after QWidget and document setup.
        self._initVal()
        self._initUi(hint=["min", "max", "close"])

        icon = self.windowIcon()
        if icon.isNull():
            icon = QFileIconProvider().icon(
                QFileInfo(QCoreApplication.applicationFilePath())
            )

        self.setWindowIcon(icon)

        layout = self.layout()
        layout.setContentsMargins(0, 0, 0, 0)
        assert isinstance(layout, QVBoxLayout)

        title_bar = self.getTitleBar()
        assert title_bar is not None

        # Replace the layout's menu row with the complete title bar.
        layout.setMenuBar(title_bar)
        title_bar.setMenuBar(self._menubar)
        layout.setSpacing(0)

        self._update_window_title()
        self.adjustSize()

    def showEvent(self, event: QShowEvent) -> None:
        # Bypass AbstractDocumentWindow's native title-bar flag changes.
        QWidget.showEvent(self, event)

        if not self._restore_session_pending:
            return

        self._restore_session_pending = False
        if self._active_document is None:
            self.restoreSession()

    def _update_window_title(self) -> None:
        app_name = self._settings.applicationName()
        entry = self._active_document

        if entry is None:
            self.setWindowTitle(app_name)
        else:
            name = entry.path.name if entry.path is not None else "Untitled"
            self.setWindowTitle(f"{name} - {app_name}")

    def closeDocument(self) -> bool:
        closed = super().closeDocument()
        if closed:
            self._update_window_title()
        return closed
    