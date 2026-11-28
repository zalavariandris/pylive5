"""Generic file actions keep persistence separate from GUI decisions."""

from pathlib import Path
from typing import Self

import pytest
from pytestqt.qtbot import QtBot
from qtpy.QtCore import QSettings
from qtpy.QtWidgets import QWidget

from GraphCook.examples.qt_integration import async_eager_qdageditor2 as editor


class TextDocument(editor.DocumentModel):
    def __init__(self, text: str) -> None:
        super().__init__()
        self.text = text

    def serialize(self) -> bytes:
        return self.text.encode("utf-8")

    @classmethod
    def deserialize(cls, contents: bytes) -> Self:
        return cls(contents.decode("utf-8"))


@pytest.fixture
def actions(qtbot: QtBot) -> editor.DocumentActions:
    parent = QWidget()
    qtbot.addWidget(parent)
    return editor.DocumentActions(TextDocument, parent, file_filter="Text Files (*.txt)")


def test_open_uses_document_type_and_dialog_parent(
    actions: editor.DocumentActions, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    filename = tmp_path / "document.txt"
    filename.write_text("Árvíztűrő", encoding="utf-8")

    def choose_file(parent: QWidget, title: str, initial: str, file_filter: str) -> tuple[str, str]:
        assert parent is actions.parent()
        assert file_filter == "Text Files (*.txt)"
        return str(filename), ""

    monkeypatch.setattr(editor.QFileDialog, "getOpenFileName", choose_file)
    opened: list[editor.DocumentModel] = []
    actions.documentOpened.connect(opened.append)
    actions.open_action.trigger()
    document = actions.document()
    assert isinstance(document, TextDocument)
    assert document.text == "Árvíztűrő"
    assert document.path == filename
    assert opened == [document]
    assert actions.save_action.isEnabled()
    assert actions.save_as_action.isEnabled()


def test_first_save_chooses_path_then_saves_directly(
    actions: editor.DocumentActions, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    document = TextDocument("initial")
    actions.setDocument(document)
    filename = tmp_path / "new.txt"
    dialogs: list[str] = []
    saved: list[editor.DocumentModel] = []
    actions.documentSaved.connect(saved.append)

    def choose_file(*args: object) -> tuple[str, str]:
        dialogs.append("save as")
        return str(filename), ""

    monkeypatch.setattr(editor.QFileDialog, "getSaveFileName", choose_file)
    assert actions.save()
    document.text = "edited"
    assert actions.save()
    assert dialogs == ["save as"]
    assert saved == [document, document]
    assert filename.read_text() == "edited"


def test_save_follows_current_document_and_detach_disables_actions(
    actions: editor.DocumentActions, tmp_path: Path,
) -> None:
    first, second = TextDocument("first"), TextDocument("second")
    first.save_as(tmp_path / "first.txt")
    second.save_as(tmp_path / "second.txt")
    actions.setDocument(first)
    first.text = "unsaved first"
    actions.setDocument(second)
    second.text = "saved second"
    actions.save_action.trigger()
    assert (tmp_path / "first.txt").read_text() == "first"
    assert (tmp_path / "second.txt").read_text() == "saved second"
    actions.setDocument(None)
    assert actions.open_action.isEnabled()
    assert not actions.save_action.isEnabled()
    assert not actions.save_as_action.isEnabled()
    assert not actions.save()
    assert not actions.save_as()


@pytest.mark.parametrize("operation", ["open", "save_as"])
def test_cancelled_dialog_keeps_current_document(
    actions: editor.DocumentActions, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    document = TextDocument("current")
    filename = tmp_path / "current.txt"
    document.save_as(filename)
    document.text = "unsaved"
    actions.setDocument(document)
    monkeypatch.setattr(editor.QFileDialog, "getOpenFileName", lambda *args: ("", ""))
    monkeypatch.setattr(editor.QFileDialog, "getSaveFileName", lambda *args: ("", ""))
    events: list[object] = []
    actions.documentOpened.connect(events.append)
    actions.documentSaved.connect(events.append)
    actions.errorOccurred.connect(events.append)
    assert not getattr(actions, operation)()
    assert actions.document() is document
    assert document.path == filename
    assert document.text == "unsaved"
    assert filename.read_text() == "current"
    assert events == []


def test_failed_open_reports_error_and_preserves_current_document(
    actions: editor.DocumentActions, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    document = TextDocument("current")
    actions.setDocument(document)
    filename = tmp_path / "invalid.txt"
    filename.write_bytes(b"\xff")
    monkeypatch.setattr(editor.QFileDialog, "getOpenFileName", lambda *args: (str(filename), ""))
    errors: list[str] = []
    actions.errorOccurred.connect(errors.append)
    assert not actions.open()
    assert actions.document() is document
    assert len(errors) == 1
    assert errors[0].startswith("Could not open file:")


@pytest.mark.parametrize("deleted", [False, True], ids=["changed", "deleted"])
def test_model_reports_external_change_without_showing_dialog(
    tmp_path: Path, deleted: bool,
) -> None:
    filename = tmp_path / "document.txt"
    filename.write_text("original")
    document = TextDocument.open(filename)
    document.text = "local edit"
    if deleted:
        filename.unlink()
    else:
        filename.write_text("external")
    with pytest.raises(editor.FileChangedError):
        document.save()
    assert document.path == filename
    assert document.text == "local edit"
    assert not filename.exists() if deleted else filename.read_text() == "external"

    document.save(force=True)
    assert filename.read_text() == "local edit"
    document.text = "next edit"
    document.save()  # Successful forced saving established a new baseline.
    assert filename.read_text() == "next edit"


@pytest.mark.parametrize("overwrite", [False, True], ids=["decline", "accept"])
def test_gui_asks_before_overwriting_external_edits(
    actions: editor.DocumentActions, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, overwrite: bool,
) -> None:
    filename = tmp_path / "document.txt"
    document = TextDocument("original")
    document.save_as(filename)
    document.text = "local edit"
    filename.write_text("external")
    actions.setDocument(document)
    prompts: list[str] = []
    saved: list[editor.DocumentModel] = []
    actions.documentSaved.connect(saved.append)

    def answer(
        parent: QWidget, title: str, text: str,
        buttons: editor.QMessageBox.StandardButton,
        default: editor.QMessageBox.StandardButton,
    ) -> editor.QMessageBox.StandardButton:
        assert parent is actions.parent()
        assert default == editor.QMessageBox.StandardButton.No
        prompts.append(text)
        return editor.QMessageBox.StandardButton.Yes if overwrite else editor.QMessageBox.StandardButton.No

    monkeypatch.setattr(editor.QMessageBox, "question", answer)
    assert actions.save() is overwrite
    assert len(prompts) == 1
    assert str(filename) in prompts[0]
    assert filename.read_text() == ("local edit" if overwrite else "external")
    assert saved == ([document] if overwrite else [])


def test_save_as_existing_destination_uses_file_dialog_confirmation(
    actions: editor.DocumentActions, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    document = TextDocument("new contents")
    actions.setDocument(document)
    filename = tmp_path / "existing.txt"
    filename.write_text("previous contents")
    # The model alone refuses to replace an unrelated existing file.
    with pytest.raises(editor.FileChangedError):
        document.save_as(filename)

    def choose_confirmed_destination(*args: object, **kwargs: object) -> tuple[str, str]:
        options = kwargs.get("options", editor.QFileDialog.Option(0))
        assert not options & editor.QFileDialog.Option.DontConfirmOverwrite
        # Returning a filename represents accepting the dialog's replacement prompt.
        return str(filename), ""

    prompts: list[object] = []
    monkeypatch.setattr(editor.QFileDialog, "getSaveFileName", choose_confirmed_destination)
    monkeypatch.setattr(editor.QMessageBox, "question", lambda *args: prompts.append(args))
    assert actions.save_as()
    assert prompts == []  # No second confirmation after the file dialog.
    assert document.path == filename
    assert filename.read_text() == "new contents"


def test_save_failure_keeps_path_and_reports_error(
    actions: editor.DocumentActions, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    document = TextDocument("original")
    original = tmp_path / "original.txt"
    document.save_as(original)
    actions.setDocument(document)
    missing_parent = tmp_path / "missing" / "new.txt"
    monkeypatch.setattr(
        editor.QFileDialog, "getSaveFileName", lambda *args: (str(missing_parent), ""),
    )
    errors: list[str] = []
    saved: list[editor.DocumentModel] = []
    actions.errorOccurred.connect(errors.append)
    actions.documentSaved.connect(saved.append)
    assert not actions.save_as()
    assert document.path == original
    assert original.read_text() == "original"
    assert len(errors) == 1 and errors[0].startswith("Could not save file:")
    assert saved == []


def test_document_switch_during_save_as_cancels_the_old_save(
    actions: editor.DocumentActions, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = TextDocument("first"), TextDocument("second")
    actions.setDocument(first)
    filename = tmp_path / "unused.txt"

    def choose_after_switch(*args: object) -> tuple[str, str]:
        actions.setDocument(second)
        return str(filename), ""

    monkeypatch.setattr(editor.QFileDialog, "getSaveFileName", choose_after_switch)
    assert not actions.save_as()
    assert actions.document() is second
    assert not filename.exists()
    assert first.path is None
    assert second.path is None


def recent_paths(actions: editor.DocumentActions) -> list[str]:
    actions.open_recent_menu.aboutToShow.emit()
    return [action.text() for action in actions.open_recent_menu.actions()]


def test_recent_menu_opens_the_selected_file_without_a_dialog(
    actions: editor.DocumentActions, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert not actions.open_recent_menu.isEnabled()
    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    first.write_text("first")
    second.write_text("second")
    assert actions.open_file(first)
    assert actions.open_file(second)
    assert recent_paths(actions) == [str(second), str(first)]

    def unexpected_dialog(*args: object) -> tuple[str, str]:
        raise AssertionError("Opening a recent file should not show a file picker")

    monkeypatch.setattr(editor.QFileDialog, "getOpenFileName", unexpected_dialog)
    opened: list[editor.DocumentModel] = []
    actions.documentOpened.connect(opened.append)
    actions.open_recent_menu.actions()[1].trigger()
    assert isinstance(actions.document(), TextDocument)
    assert actions.document().text == "first"
    assert opened == [actions.document()]
    assert recent_paths(actions) == [str(first), str(second)]
    actions.setDocument(None)
    assert actions.open_recent_menu.isEnabled()
    actions.open_recent_menu.actions()[1].trigger()
    assert actions.document().path == second


def test_recent_files_are_unique_limited_to_five_and_persisted(
    qtbot: QtBot, tmp_path: Path,
) -> None:
    parent = QWidget()
    qtbot.addWidget(parent)
    settings_path = str(tmp_path / "settings.ini")
    settings = QSettings(settings_path, QSettings.Format.IniFormat)
    actions = editor.DocumentActions(TextDocument, parent, settings=settings)
    paths = [tmp_path / f"document-{number}.txt" for number in range(6)]
    for path in paths:
        path.write_text(path.name)
        assert actions.open_file(path)
    assert recent_paths(actions) == [str(path) for path in reversed(paths[1:])]

    # A different spelling of the same absolute path should not add a duplicate.
    alias = tmp_path / "nested" / ".." / paths[3].name
    assert actions.open_file(alias)
    expected = [str(paths[index]) for index in (3, 5, 4, 2, 1)]
    assert recent_paths(actions) == expected
    restored_settings = QSettings(settings_path, QSettings.Format.IniFormat)
    assert restored_settings.value("recentFiles", [], type=list) == expected
    restored = editor.DocumentActions(TextDocument, parent, settings=restored_settings)
    assert restored.document() is None
    assert restored.open_recent_menu.isEnabled()
    assert recent_paths(restored) == expected


def test_open_dialog_save_and_save_as_all_update_recent_files(
    actions: editor.DocumentActions, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    first.write_text("first")
    monkeypatch.setattr(editor.QFileDialog, "getOpenFileName", lambda *args: (str(first), ""))
    actions.open_action.trigger()
    assert recent_paths(actions) == [str(first)]
    monkeypatch.setattr(editor.QFileDialog, "getSaveFileName", lambda *args: (str(second), ""))
    actions.save_as_action.trigger()
    assert recent_paths(actions) == [str(second), str(first)]

    actions.setDocument(TextDocument.open(first))
    assert recent_paths(actions) == [str(second), str(first)]
    actions.save_action.trigger()
    assert recent_paths(actions) == [str(first), str(second)]

    third = tmp_path / "untitled.txt"
    actions.setDocument(TextDocument("previously untitled"))
    monkeypatch.setattr(editor.QFileDialog, "getSaveFileName", lambda *args: (str(third), ""))
    actions.save_action.trigger()
    assert recent_paths(actions) == [str(third), str(first), str(second)]


@pytest.mark.parametrize("missing", [False, True], ids=["invalid", "missing"])
def test_unavailable_recent_file_preserves_current_document_and_history(
    actions: editor.DocumentActions, tmp_path: Path, missing: bool,
) -> None:
    previous, current = tmp_path / "previous.txt", tmp_path / "current.txt"
    previous.write_text("previous")
    current.write_text("current")
    actions.open_file(previous)
    actions.open_file(current)
    document = actions.document()
    before = recent_paths(actions)
    if missing:
        previous.unlink()
    else:
        previous.write_bytes(b"\xff")
    errors: list[str] = []
    actions.errorOccurred.connect(errors.append)
    actions.open_recent_menu.actions()[1].trigger()
    assert actions.document() is document
    assert document.path == current
    assert recent_paths(actions) == before
    assert len(errors) == 1
    assert errors[0].startswith("Could not open file:")


@pytest.mark.parametrize("cancelled", [False, True], ids=["failed", "cancelled"])
def test_unsuccessful_save_as_does_not_change_recent_files(
    actions: editor.DocumentActions, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, cancelled: bool,
) -> None:
    original = tmp_path / "original.txt"
    original.write_text("original")
    actions.open_file(original)
    destination = "" if cancelled else str(tmp_path / "missing" / "new.txt")
    monkeypatch.setattr(editor.QFileDialog, "getSaveFileName", lambda *args: (destination, ""))
    assert not actions.save_as()
    assert recent_paths(actions) == [str(original)]
    assert actions.document().path == original
