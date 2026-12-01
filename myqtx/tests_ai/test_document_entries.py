"""DocumentEntry lifecycle and persistence with models that are not QObjects."""

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from qtpy.QtCore import QByteArray, QSettings
from qtpy.QtGui import QCloseEvent
from qtpy.QtWidgets import QApplication, QFileDialog, QMessageBox, QWidget

from myqtx.document_model import document_model as module


@dataclass
class Payload:
    contents: bytes = b""


class View(QWidget):
    reject_close = False

    def closeEvent(self, event: QCloseEvent) -> None:
        if self.reject_close:
            event.ignore()
        else:
            event.accept()


class Window(module.AbstractDocumentWindow[Payload]):
    def __init__(self, settings: QSettings) -> None:
        self.fail_create = False
        self.fail_view = False
        self.fail_serialize = False
        self.destroyed: list[Payload] = []
        super().__init__(settings=settings)

    def deserializeDocumentModel(self, data: bytes | None) -> Payload:
        if self.fail_create:
            raise ValueError("Cannot create model")
        return Payload(b"" if data is None else data)

    def serializeDocumentModel(self, document: Payload) -> bytes:
        if self.fail_serialize:
            raise ValueError("Cannot serialize model")
        return document.contents

    def createDocumentView(self, document: Payload) -> View:
        if self.fail_view:
            raise ValueError("Cannot create view")
        return View()

    def destroyDocumentModel(self, document: Payload) -> None:
        self.destroyed.append(document)


@pytest.fixture
def window(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Window]:
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: QMessageBox.StandardButton.Ok)
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    result = Window(settings)
    try:
        yield result
    finally:
        entry = result.activeDocument()
        if entry is not None:
            assert isinstance(entry.view, View)
            entry.view.reject_close = False
        result.closeDocument()
        result.close()


def open_bound(window: Window, tmp_path: Path) -> module.DocumentEntry[Payload]:
    path = tmp_path / "source.bin"
    path.write_bytes(b"original")
    assert window.openDocument(path)
    entry = window.activeDocument()
    assert entry is not None
    return entry


@pytest.mark.parametrize("failure", ["fail_create", "fail_view"])
def test_failed_new_preserves_active_entry_and_binding(
    window: Window, tmp_path: Path, failure: str,
) -> None:
    original = open_bound(window, tmp_path)
    binding = original.path, original.file_stamp
    setattr(window, failure, True)
    assert not window.newDocument()
    assert window.activeDocument() is original
    assert (original.path, original.file_stamp) == binding
    assert all(model is not original.model for model in window.destroyed)
    assert len(window.destroyed) == (1 if failure == "fail_view" else 0)


@pytest.mark.parametrize("operation", ["new", "open", "restore"])
def test_rejected_close_keeps_entry_and_cleans_up_candidate(
    window: Window, tmp_path: Path, operation: str,
) -> None:
    original = open_bound(window, tmp_path)
    binding = original.path, original.file_stamp
    window.storeSession()
    assert isinstance(original.view, View)
    original.view.reject_close = True
    if operation == "new":
        assert not window.newDocument()
    elif operation == "open":
        assert not window.openDocument(original.path)
    else:
        assert not window.restoreSession()
    assert window.activeDocument() is original
    assert (original.path, original.file_stamp) == binding
    assert len(window.destroyed) == 1
    assert window.destroyed[0] is not original.model


def test_replacement_and_close_keep_file_identity_per_entry(
    window: Window, tmp_path: Path,
) -> None:
    original = open_bound(window, tmp_path)
    assert window.newDocument()
    replacement = window.activeDocument()
    assert replacement is not None and replacement is not original
    assert replacement.path is None and replacement.file_stamp is None
    assert window.destroyed == [original.model]
    assert window.closeDocument()
    assert window.activeDocument() is None
    assert window.closeDocument()
    assert len(window.destroyed) == 2


def test_save_as_then_save_updates_the_same_entry(
    window: Window, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "saved.bin"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(path), ""))
    assert window.newDocument()
    entry = window.activeDocument()
    assert entry is not None
    entry.model.contents = b"first"
    assert window.saveDocument()
    assert window.activeDocument() is entry
    assert entry.path == path
    assert entry.file_stamp == module.FileStamp.from_stat(path.stat())
    entry.model.contents = b"second"
    assert window.saveDocument()
    assert path.read_bytes() == b"second"
    assert entry.file_stamp == module.FileStamp.from_stat(path.stat())
    assert window._recent_files == [str(path)]


def test_failed_save_as_preserves_binding_and_file(
    window: Window, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = open_bound(window, tmp_path)
    binding = entry.path, entry.file_stamp
    target = tmp_path / "other.bin"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(target), ""))

    def fail(path: Path, contents: bytes) -> module.FileStamp:
        raise OSError("Write failed")

    monkeypatch.setattr(module, "write_bytes_atomic", fail)
    assert not window.saveDocumentAs()
    assert (entry.path, entry.file_stamp) == binding
    assert entry.path is not None and entry.path.read_bytes() == b"original"
    assert not target.exists()


def test_save_as_does_not_save_replaced_entry(
    window: Window, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = open_bound(window, tmp_path)
    target = tmp_path / "wrong.bin"

    def choose(*args: object) -> tuple[str, str]:
        assert window.newDocument()
        return str(target), ""

    monkeypatch.setattr(QFileDialog, "getSaveFileName", choose)
    assert not window.saveDocumentAs()
    assert window.activeDocument() is not original
    assert not target.exists()


def test_external_change_requires_confirmation(
    window: Window, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = open_bound(window, tmp_path)
    assert entry.path is not None
    entry.path.write_bytes(b"external changes")
    entry.model.contents = b"edited"
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.No)
    assert not window.saveDocument()
    assert entry.path.read_bytes() == b"external changes"
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
    assert window.saveDocument()
    assert entry.path.read_bytes() == b"edited"


def test_session_restores_unsaved_content_and_original_file_stamp(
    window: Window, tmp_path: Path,
) -> None:
    entry = open_bound(window, tmp_path)
    stamp = entry.file_stamp
    entry.model.contents = b"\x00\xffunsaved"
    assert window.close()
    assert window.activeDocument() is None
    assert window.restoreSession()
    restored = window.activeDocument()
    assert restored is not None and restored is not entry
    assert restored.model.contents == b"\x00\xffunsaved"
    assert restored.path == entry.path
    assert restored.file_stamp == stamp
    assert restored.path is not None and restored.path.read_bytes() == b"original"
    assert window.saveDocument()
    assert restored.path.read_bytes() == restored.model.contents


def test_failed_session_serialization_preserves_previous_session(window: Window) -> None:
    assert window.newDocument()
    entry = window.activeDocument()
    assert entry is not None
    entry.model.contents = b"recoverable"
    window.storeSession()
    window.fail_serialize = True
    with pytest.raises(ValueError, match="Cannot serialize"):
        window.storeSession()
    assert bytes(window._settings.value("session/contents")) == b"recoverable"
    assert not window.close()
    assert window.activeDocument() is entry


def test_empty_document_and_empty_window_sessions_are_distinct(window: Window) -> None:
    assert window.newDocument()
    window.storeSession()
    assert bytes(window._settings.value("session/contents")) == b""
    assert window.restoreSession()
    assert window.activeDocument() is not None
    assert window.closeDocument()
    window.storeSession()
    assert not window._settings.contains("session/contents")
    assert window.close()


def test_corrupt_session_preserves_current_entry(window: Window) -> None:
    assert window.newDocument()
    entry = window.activeDocument()
    window._settings.setValue("session/version", 1)
    window._settings.setValue("session/contents", QByteArray(b"other"))
    window._settings.setValue("session/size", "12")
    assert not window.restoreSession()
    assert window.activeDocument() is entry
