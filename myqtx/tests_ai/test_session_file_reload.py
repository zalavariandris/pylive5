"""Startup recovery through the document window used by GraphCook."""

import json
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import Mock

import pytest
from qtpy.QtCore import QSettings
from qtpy.QtWidgets import QApplication, QMessageBox, QWidget

from myqtx.widgets.abstract_document_window import AbstractDocumentWindow, FileStamp


class Window(AbstractDocumentWindow[dict[str, str]]):
    def __init__(self, settings: QSettings) -> None:
        self.destroyed_models: list[dict[str, str]] = []
        super().__init__(settings)

    def deserializeDocumentModel(self, data: bytes | None) -> dict[str, str]:
        return json.loads(data) if data is not None else {"script": ""}

    def serializeDocumentModel(self, document: dict[str, str]) -> bytes:
        return json.dumps(document).encode("utf-8")

    def createDocumentView(self, document: dict[str, str]) -> QWidget:
        return QWidget()

    def destroyDocumentView(self, view: QWidget) -> None:
        view.deleteLater()

    def destroyDocumentModel(self, document: dict[str, str]) -> None:
        self.destroyed_models.append(document)


@pytest.fixture
def make_window(
    qapp: QApplication, tmp_path: Path,
) -> Iterator[Callable[[], Window]]:
    windows: list[Window] = []

    def make() -> Window:
        settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
        window = Window(settings)
        windows.append(window)
        return window

    yield make
    for window in windows:
        window.closeDocument()
        # Dispose without writing another session, as with abrupt termination.
        window._closed = True
        window.close()
        window.deleteLater()


@pytest.mark.parametrize("reload_file", [True, False])
def test_save_without_clean_close_prompts_on_next_launch(
    make_window: Callable[[], Window], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, reload_file: bool,
) -> None:
    path = tmp_path / "graph.json"
    path.write_text(json.dumps({"script": "original"}), encoding="utf-8")
    initial = make_window()
    assert initial.openDocument(path)
    assert initial.close()  # Establish the previous launch's session.

    question = Mock(return_value=(
        QMessageBox.StandardButton.Yes if reload_file else QMessageBox.StandardButton.No
    ))
    monkeypatch.setattr(QMessageBox, "question", question)
    running = make_window()
    running.show()  # Exercise the actual startup restore path.
    question.assert_not_called()
    entry = running.activeDocument()
    assert entry is not None
    old_stamp = entry.file_stamp
    snapshot = bytes(running._settings.value("session/contents"))
    entry.model["script"] = "updated and saved script"
    running.documentChanged.emit(entry.model)
    assert running.saveDocument()
    assert bytes(running._settings.value("session/contents")) == snapshot

    # Bypass closeEvent so it cannot update the session.
    assert running.closeDocument()
    running._closed = True
    running.close()

    relaunched = make_window()
    relaunched.show()
    question.assert_called_once()
    assert question.call_args.args[-1] == QMessageBox.StandardButton.No
    restored = relaunched.activeDocument()
    assert restored is not None
    assert restored.path == path
    assert not restored.modified
    assert restored.model["script"] == (
        "updated and saved script" if reload_file else "original"
    )
    assert restored.file_stamp == (
        FileStamp.from_stat(path.stat()) if reload_file else old_stamp
    )
    assert len(relaunched.destroyed_models) == (1 if reload_file else 0)
    if not reload_file:
        question.reset_mock()
        assert not relaunched.saveDocument()
        question.assert_called_once()  # The old baseline still protects the file.


@pytest.mark.parametrize("scenario", ["invalid", "decline", "unchanged", "missing", "no_stamp"])
def test_recovery_keeps_unsaved_session_when_file_is_not_reloaded(
    make_window: Callable[[], Window], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, scenario: str,
) -> None:
    path = tmp_path / "graph.json"
    path.write_text(json.dumps({"script": "original"}), encoding="utf-8")
    initial = make_window()
    assert initial.openDocument(path)
    entry = initial.activeDocument()
    assert entry is not None
    entry.model["script"] = "unsaved session edits"
    initial.documentChanged.emit(entry.model)
    if scenario == "no_stamp":
        entry.file_stamp = None
    old_stamp = entry.file_stamp
    assert initial.close()

    if scenario in {"invalid", "decline", "no_stamp"}:
        path.write_text("invalid JSON", encoding="utf-8")
    elif scenario == "missing":
        path.unlink()

    question = Mock(return_value=(
        QMessageBox.StandardButton.No if scenario == "decline"
        else QMessageBox.StandardButton.Yes
    ))
    warning = Mock()
    monkeypatch.setattr(QMessageBox, "question", question)
    monkeypatch.setattr(QMessageBox, "warning", warning)
    relaunched = make_window()
    relaunched.show()
    restored = relaunched.activeDocument()
    assert restored is not None
    assert restored.model == {"script": "unsaved session edits"}
    assert restored.modified
    assert restored.path == path
    assert restored.file_stamp == old_stamp
    assert not relaunched.destroyed_models
    if scenario in {"invalid", "decline"}:
        question.assert_called_once()
    else:
        question.assert_not_called()
    if scenario == "invalid":
        warning.assert_called_once()
    else:
        warning.assert_not_called()
