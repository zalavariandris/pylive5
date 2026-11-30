"""Exercise reusable document workflows with opaque binary contents."""

from pathlib import Path
from typing import Self

import pytest
from pytestqt.qtbot import QtBot
from qtpy.QtCore import QByteArray, QSettings
from qtpy.QtGui import QCloseEvent
from qtpy.QtWidgets import QFileDialog, QMessageBox

from myqtx.document_model.document_model import (
    DocumentModel, DocumentView, DocumentWindow, FileChangedError,
)


class BinaryDocument(DocumentModel):
    def __init__(self, contents: bytes = b"") -> None:
        super().__init__()
        self.contents = contents
        self.close_calls = 0

    def serialize(self) -> bytes:
        return self.contents

    @classmethod
    def deserialize(cls, contents: bytes) -> Self:
        return cls(contents)

    def close(self) -> None:
        self.close_calls += 1


class BinaryView(DocumentView):
    def __init__(self, document: BinaryDocument) -> None:
        super().__init__()
        self._document = document
        self.reject_close = False

    def document(self) -> BinaryDocument:
        return self._document

    def closeEvent(self, event: QCloseEvent) -> None:
        if self.reject_close:
            event.ignore()
        else:
            event.accept()


class BinaryWindow(DocumentWindow):
    document_type = BinaryDocument
    file_filter = "Binary files (*.bin)"

    def createDocumentView(self, document: DocumentModel) -> BinaryView:
        assert isinstance(document, BinaryDocument)
        return BinaryView(document)


@pytest.fixture
def settings(tmp_path: Path) -> QSettings:
    return QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)


@pytest.fixture
def warnings(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    messages: list[str] = []

    def warn(*args: object) -> QMessageBox.StandardButton:
        messages.append(str(args[2]))
        return QMessageBox.StandardButton.Ok

    monkeypatch.setattr(QMessageBox, "warning", warn)
    return messages


@pytest.fixture
def window(qtbot: QtBot, settings: QSettings, warnings: list[str]) -> BinaryWindow:
    result = BinaryWindow(settings=settings)
    qtbot.addWidget(result)
    return result


def test_new_retires_old_document_and_resets_file_identity(
    window: BinaryWindow, tmp_path: Path,
) -> None:
    filename = tmp_path / "original.bin"
    filename.write_bytes(b"original")
    assert window.openDocument(filename)
    previous = window.activeDocument()
    assert window.newDocument()
    assert previous.close_calls == 1
    assert window.activeDocument().path is None
    assert window.activeDocument().serialize() == b""


def test_failed_open_preserves_current_document(
    window: BinaryWindow, tmp_path: Path, warnings: list[str],
) -> None:
    assert window.newDocument()
    original = window.activeDocument()
    original.contents = b"unsaved"
    assert not window.openDocument(tmp_path / "missing.bin")
    assert window.activeDocument() is original
    assert original.close_calls == 0
    assert original.contents == b"unsaved"
    assert warnings


def test_failed_view_factory_releases_new_model_and_keeps_old(
    window: BinaryWindow, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert window.newDocument()
    original = window.activeDocument()
    created: list[DocumentModel] = []

    def fail(document: DocumentModel) -> DocumentView:
        created.append(document)
        raise RuntimeError("view failed")

    monkeypatch.setattr(window, "createDocumentView", fail)
    assert not window.newDocument()
    assert window.activeDocument() is original
    assert original.close_calls == 0
    assert created[0].close_calls == 1


def test_save_as_and_save_remember_files(
    window: BinaryWindow, settings: QSettings, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    filename = tmp_path / "saved.bin"

    def choose(*args: object) -> tuple[str, str]:
        assert args[0] is window
        assert args[3] == window.file_filter
        return str(filename), ""

    monkeypatch.setattr(QFileDialog, "getSaveFileName", choose)
    assert window.newDocument()
    document = window.activeDocument()
    document.contents = b"first"
    assert window.saveDocument()
    assert filename.read_bytes() == b"first"
    document.contents = b"second"
    assert window.saveDocument()
    assert filename.read_bytes() == b"second"
    assert settings.value("recentFiles", [], type=list) == [str(filename)]


@pytest.mark.parametrize("bound", [False, True])
@pytest.mark.parametrize("contents", [b"", b"\x00\xff\x80not JSON\n"])
def test_settings_round_trip_preserves_bytes_and_file_baseline(
    window: BinaryWindow, settings: QSettings, tmp_path: Path, qtbot: QtBot,
    bound: bool, contents: bytes,
) -> None:
    assert window.newDocument()
    document = window.activeDocument()
    filename = tmp_path / "source.bin"
    if bound:
        document.contents = b"disk baseline"
        document.save_as(filename)
    original_stamp = document.file_stamp
    document.contents = contents
    assert window.close()
    window.closeEvent(QCloseEvent())  # A repeated close must not erase the snapshot.
    assert document.close_calls == 1

    reloaded = QSettings(settings.fileName(), QSettings.Format.IniFormat)
    stored = reloaded.value("session/contents")
    assert isinstance(stored, QByteArray)
    assert bytes(stored) == contents
    restored_window = BinaryWindow(settings=reloaded)
    qtbot.addWidget(restored_window)
    assert restored_window.restoreSession()
    restored = restored_window.activeDocument()
    assert restored.serialize() == contents
    assert restored.file_stamp == original_stamp
    assert restored.path == (filename if bound else None)
    if bound:
        assert filename.read_bytes() == b"disk baseline"
        restored.save()  # Unsaved session edits are not external file changes.
        assert filename.read_bytes() == contents


def test_restored_document_detects_external_edit(
    window: BinaryWindow, settings: QSettings, tmp_path: Path, qtbot: QtBot,
) -> None:
    filename = tmp_path / "source.bin"
    filename.write_bytes(b"original")
    assert window.openDocument(filename)
    window.activeDocument().contents = b"unsaved"
    assert window.close()
    filename.write_bytes(b"external replacement with a different size")

    restored = BinaryWindow(settings=settings)
    qtbot.addWidget(restored)
    assert restored.restoreSession()
    with pytest.raises(FileChangedError):
        restored.activeDocument().save()
    assert filename.read_bytes().startswith(b"external")


def test_close_document_clears_session_on_exit(
    window: BinaryWindow, settings: QSettings,
) -> None:
    assert window.newDocument()
    window.storeSession()
    assert window.closeDocument()
    assert window.close()
    assert not settings.contains("session/contents")


def test_serialization_failure_cancels_exit_and_preserves_session(
    window: BinaryWindow, settings: QSettings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert window.newDocument()
    document = window.activeDocument()
    document.contents = b"recoverable"
    window.storeSession()

    def fail() -> bytes:
        raise ValueError("cannot serialize")

    with monkeypatch.context() as patch:
        patch.setattr(document, "serialize", fail)
        assert not window.close()
        assert window.activeDocument() is document
        assert document.close_calls == 0
        assert bytes(settings.value("session/contents")) == b"recoverable"


@pytest.mark.parametrize("operation", ["new", "open", "restore"])
def test_rejected_close_keeps_current_document(
    window: BinaryWindow, settings: QSettings, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    assert window.newDocument()
    current = window.activeDocument()
    current.contents = b"session"
    window.storeSession()
    view = window._current_document_view
    view.reject_close = True
    created: list[DocumentModel] = []
    factory = window.createDocumentView
    destroyed: list[DocumentModel] = []
    destroy = window.destroyDocumentView

    def record(document: DocumentModel) -> DocumentView:
        created.append(document)
        return factory(document)

    def record_teardown(view: DocumentView) -> None:
        document = view.document()
        assert document.close_calls == 0
        destroyed.append(document)
        destroy(view)

    monkeypatch.setattr(window, "createDocumentView", record)
    monkeypatch.setattr(window, "destroyDocumentView", record_teardown)
    try:
        if operation == "new":
            assert not window.newDocument()
        elif operation == "open":
            filename = tmp_path / "other.bin"
            filename.write_bytes(b"other")
            assert not window.openDocument(filename)
        else:
            assert not window.restoreSession()
        assert window.activeDocument() is current
        assert current.close_calls == 0
        assert created[0].close_calls == 1
        assert destroyed == created
    finally:
        view.reject_close = False


def test_close_detaches_view_before_closing_document(
    window: BinaryWindow, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert window.newDocument()
    document = window.activeDocument()
    view = window._current_document_view
    destroyed: list[DocumentView] = []
    destroy = window.destroyDocumentView

    def detach(view: DocumentView) -> None:
        assert window.activeDocument() is None
        assert document.close_calls == 0
        # A teardown hook may make document() unavailable immediately.
        view._document = None
        destroyed.append(view)
        destroy(view)

    monkeypatch.setattr(window, "destroyDocumentView", detach)
    assert window.closeDocument()
    assert document.close_calls == 1
    assert window.closeDocument()
    assert destroyed == [view]


def test_corrupt_session_does_not_replace_current_document(
    window: BinaryWindow, settings: QSettings, warnings: list[str],
) -> None:
    assert window.newDocument()
    current = window.activeDocument()
    settings.setValue("session/version", 1)
    settings.setValue("session/contents", "not bytes")
    assert not window.restoreSession()
    assert window.activeDocument() is current
    assert current.close_calls == 0
    assert warnings


def test_view_close_does_not_close_shared_document(qtbot: QtBot) -> None:
    document = BinaryDocument()
    first, second = BinaryView(document), BinaryView(document)
    qtbot.addWidget(first)
    qtbot.addWidget(second)
    assert first.close()
    assert document.close_calls == 0
    assert second.document() is document
    document.close()
