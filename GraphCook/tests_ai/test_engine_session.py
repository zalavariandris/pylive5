"""Session recovery preserves edits and the original file's conflict baseline."""

import asyncio
import json
import os
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from pytestqt.qtbot import QtBot
from qasync import QEventLoop
from qtpy.QtCore import QPointF, Qt
from qtpy.QtWidgets import QApplication, QMessageBox, QWidget

from GraphCook.examples.qt_integration import async_eager_qdageditor2 as editor
from graphcook.core.graph import Graph
from graphcook.eager_observable_engine import NodeId, OperatorHandle


SCRIPT = "def value(number=3): return number\ndef double(value): return value * 2\n"


@pytest.fixture
def qt_loop(qapp: QApplication) -> Iterator[QEventLoop]:
    loop = QEventLoop(qapp)
    asyncio.set_event_loop(loop)
    try:
        yield loop
    finally:
        loop.run_until_complete(asyncio.sleep(0))
        loop.close()
        asyncio.set_event_loop(None)


@pytest.fixture
def document(qt_loop: QEventLoop) -> Iterator[editor.EngineDocument]:
    graph = Graph[NodeId, editor._NodeConfig]()
    graph.add_node(NodeId("source"), editor._NodeConfig(
        __operator__=OperatorHandle("value"), kwargs={"number": 3},
    ))
    graph.add_node(NodeId("target"), editor._NodeConfig(
        __operator__=OperatorHandle("double"), kwargs={},
    ))
    graph.add_link(NodeId("source"), NodeId("target"), "value")
    document = editor.EngineDocument(SCRIPT, graph)
    try:
        yield document
    finally:
        document.close()


@pytest.fixture
def session(tmp_path: Path) -> editor.DocumentSession[editor.EngineDocument]:
    return editor.DocumentSession(editor.EngineDocument, tmp_path / "session.json")


@pytest.fixture
def make_window(
    qtbot: QtBot, qt_loop: QEventLoop,
    session: editor.DocumentSession[editor.EngineDocument],
) -> Iterator[Callable[[], editor.EngineDocumentWindow]]:
    windows: list[editor.EngineDocumentWindow] = []

    def create() -> editor.EngineDocumentWindow:
        window = editor.EngineDocumentWindow(session=session)
        qtbot.addWidget(window)
        windows.append(window)
        return window

    try:
        yield create
    finally:
        for window in windows:
            document = window.document()
            window.setDocument(None)
            if document is not None:
                document.close()
            window.close()


@pytest.mark.parametrize("saved", [False, True], ids=["untitled", "file-bound"])
def test_close_and_launch_restore_unsaved_content_with_a_fresh_layout(
    document: editor.EngineDocument, make_window: Callable[[], editor.EngineDocumentWindow],
    tmp_path: Path, saved: bool, monkeypatch: pytest.MonkeyPatch,
    session: editor.DocumentSession[editor.EngineDocument],
) -> None:
    filename = tmp_path / "original.cook.json"
    if saved:
        document.save_as(filename)
    original_stamp = document.file_stamp
    document.script_model.setPlainText(SCRIPT + "# unsaved Árviz\n")
    document.graph_model.setInletData("source", "number", 7, Qt.ItemDataRole.EditRole)
    expected = json.loads(document.serialize())
    window = make_window()
    window.setDocument(document)
    window.graph_edit.setNodePosition("source", QPointF(12345, 67890))

    assert window.close()
    assert not document.worker.is_alive()
    snapshot = json.loads((tmp_path / "session.json").read_bytes())
    assert snapshot["document"] == expected
    assert set(snapshot) == {"session_version", "document", "file_path", "file_stamp"}
    assert "position" not in snapshot["document"]["graph"]["nodes"]["source"]
    if saved:
        assert json.loads(filename.read_bytes())["script"] == SCRIPT
    else:
        assert not filename.exists()

    restored_window = make_window()
    assert restored_window.document() is None  # Restore only when explicitly called at launch.
    layouts: list[bool] = []
    layout_nodes = restored_window.graph_edit.layout_nodes

    def layout() -> None:
        layouts.append(True)
        layout_nodes()

    monkeypatch.setattr(restored_window.graph_edit, "layout_nodes", layout)
    restored = session.restore()
    assert restored is not None
    assert restored_window.document() is None
    assert not restored._script_pending
    restored_window.setDocument(restored)
    restored.request_script_execution()
    assert json.loads(restored.serialize()) == expected
    assert restored.path == (filename if saved else None)
    assert restored.file_stamp == original_stamp
    assert restored_window.document_actions.document() is restored
    assert layouts == [True]
    assert restored_window.graph_edit.nodePosition("source") != QPointF(12345, 67890)
    assert restored_window.graph_edit.nodePosition("source") != restored_window.graph_edit.nodePosition("target")
    assert restored._script_pending
    if saved:
        restored.save()  # Unsaved session changes alone do not count as an external edit.
        assert json.loads(filename.read_bytes()) == expected


@pytest.mark.parametrize("change", ["mtime", "size", "deleted"])
def test_external_change_while_closed_requires_confirmation_after_restore(
    document: editor.EngineDocument, make_window: Callable[[], editor.EngineDocumentWindow],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str,
    session: editor.DocumentSession[editor.EngineDocument],
) -> None:
    filename = tmp_path / "original.cook.json"
    document.save_as(filename)
    original_stamp = document.file_stamp
    document.script_model.setPlainText(SCRIPT + "# local edit\n")
    expected = document.serialize()
    window = make_window()
    window.setDocument(document)
    window.close()

    stat = filename.stat()
    if change == "mtime":
        # Identical bytes and size still conflict when the modification time changes.
        os.utime(filename, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
    elif change == "size":
        filename.write_bytes(filename.read_bytes() + b"\n")
        os.utime(filename, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    else:
        filename.unlink()
    external = filename.read_bytes() if filename.exists() else None

    restored_window = make_window()
    restored = session.restore()
    assert restored is not None
    restored_window.setDocument(restored)
    assert restored.file_stamp == original_stamp
    with pytest.raises(editor.FileChangedError):
        restored.save()

    answers = iter([QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes])
    prompts: list[str] = []

    def confirm(
        parent: QWidget, title: str, text: str,
        buttons: QMessageBox.StandardButton, default: QMessageBox.StandardButton,
    ) -> QMessageBox.StandardButton:
        assert default == QMessageBox.StandardButton.No
        prompts.append(text)
        return next(answers)

    monkeypatch.setattr(editor.QMessageBox, "question", confirm)
    assert not restored_window.document_actions.save()
    assert (filename.read_bytes() if filename.exists() else None) == external
    assert restored_window.document_actions.save()
    assert len(prompts) == 2
    assert filename.read_bytes() == expected
    assert restored.file_stamp == editor.FileStamp.from_stat(filename.stat())
    restored.save()  # The successful overwrite updated the baseline.


def test_open_remembers_the_stamp_and_atomic_failure_preserves_the_file(
    document: editor.EngineDocument, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    filename = tmp_path / "original.cook.json"
    document.save_as(filename)
    original = filename.read_bytes()
    opened = editor.EngineDocument.open(filename)
    try:
        original_stamp = opened.file_stamp
        assert original_stamp == editor.FileStamp.from_stat(filename.stat())
        opened.script_model.setPlainText(SCRIPT + "# edited\n")

        def fail_replace(path: Path, target: Path) -> Path:
            raise OSError("Replacement failed")

        with monkeypatch.context() as patch:
            patch.setattr(Path, "replace", fail_replace)
            with pytest.raises(OSError, match="Replacement failed"):
                opened.save()
        assert opened.path == filename
        assert opened.file_stamp == original_stamp
        assert filename.read_bytes() == original
        assert list(tmp_path.glob("*.tmp")) == []
    finally:
        opened.close()


@pytest.mark.parametrize("close_anyway", [False, True], ids=["cancel", "close"])
def test_failed_session_save_can_cancel_closing_without_losing_the_document(
    document: editor.EngineDocument, make_window: Callable[[], editor.EngineDocumentWindow],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, close_anyway: bool,
    session: editor.DocumentSession[editor.EngineDocument],
) -> None:
    window = make_window()
    window.setDocument(document)
    session.save(document)
    session_path = tmp_path / "session.json"
    previous = session_path.read_bytes()
    document.script_model.setPlainText(SCRIPT + "# another edit\n")

    def fail_write(path: Path, contents: bytes) -> editor.FileStamp:
        raise OSError("Disk is full")

    def confirm(
        parent: QWidget, title: str, text: str,
        buttons: QMessageBox.StandardButton, default: QMessageBox.StandardButton,
    ) -> QMessageBox.StandardButton:
        assert "Disk is full" in text
        assert default == QMessageBox.StandardButton.No
        return QMessageBox.StandardButton.Yes if close_anyway else QMessageBox.StandardButton.No

    with monkeypatch.context() as patch:
        patch.setattr(editor, "write_bytes_atomic", fail_write)
        patch.setattr(editor.QMessageBox, "question", confirm)
        assert window.close() is close_anyway
    assert session_path.read_bytes() == previous
    if close_anyway:
        assert window.document() is None
        assert not document.worker.is_alive()
    else:
        assert window.document() is document
        assert window.document_actions.document() is document
        assert document.worker.is_alive()
        assert window.close()
        assert json.loads(session_path.read_bytes())["document"]["script"].endswith("# another edit\n")


@pytest.mark.parametrize("contents", [
    b"not json", b"[]", b'{"session_version": 2}',
    b'{"session_version": 1, "file_path": 42}',
    b'{"session_version": 1, "file_stamp": {"mtime_ns": 0, "size": 0}}',
    b'{"session_version": 1, "document": {}}',
])
def test_invalid_session_does_not_attach_a_document(
    make_window: Callable[[], editor.EngineDocumentWindow], tmp_path: Path, contents: bytes,
    session: editor.DocumentSession[editor.EngineDocument],
) -> None:
    session_path = tmp_path / "session.json"
    session_path.write_bytes(contents)
    window = make_window()
    with pytest.raises((ValueError, KeyError)):
        session.restore()
    assert window.document() is None
    window.close()
    assert session_path.read_bytes() == contents


def test_missing_session_leaves_startup_to_create_a_default_document(
    make_window: Callable[[], editor.EngineDocumentWindow], tmp_path: Path,
    session: editor.DocumentSession[editor.EngineDocument],
) -> None:
    window = make_window()
    assert session.restore() is None
    assert window.document() is None
    window.close()
    assert not (tmp_path / "session.json").exists()


def test_session_uses_the_supplied_document_type_without_a_window(
    document: editor.EngineDocument, tmp_path: Path,
    session: editor.DocumentSession[editor.EngineDocument],
) -> None:
    class SpecializedDocument(editor.EngineDocument):
        pass

    document.save_as(tmp_path / "original.cook.json")
    document.script_model.setPlainText(SCRIPT + "# unsaved\n")
    session.save(document)
    specialized_session = editor.DocumentSession(SpecializedDocument, tmp_path / "session.json")
    restored = specialized_session.restore()
    assert restored is not None
    try:
        assert isinstance(restored, SpecializedDocument)
        assert restored.path == document.path
        assert restored.file_stamp == document.file_stamp
        assert restored.serialize() == document.serialize()
        assert not restored._script_pending
        assert not restored._execution_timer.isActive()
    finally:
        restored.close()


def test_closing_saves_the_current_document_after_rebinding(
    document: editor.EngineDocument, make_window: Callable[[], editor.EngineDocumentWindow],
    tmp_path: Path, session: editor.DocumentSession[editor.EngineDocument],
) -> None:
    document.save_as(tmp_path / "original.cook.json")
    session.save(document)
    replacement = editor.EngineDocument(SCRIPT + "# replacement\n", Graph[NodeId, editor._NodeConfig]())
    window = make_window()
    window.setDocument(document)
    try:
        window.setDocument(replacement)
        assert window.close()
        assert document.worker.is_alive()  # Rebinding only detached the original.
        assert not replacement.worker.is_alive()
        restored = session.restore()
        assert restored is not None
        try:
            assert restored.serialize() == replacement.serialize()
            assert restored.path is None
            assert restored.file_stamp is None
        finally:
            restored.close()
    finally:
        replacement.close()
