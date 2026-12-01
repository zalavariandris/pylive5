"""GraphCook binds its engine and view to the reusable document window."""

import asyncio
from collections.abc import Iterator
from pathlib import Path

import pytest
from pytestqt.qtbot import QtBot
from qasync import QEventLoop
from qtpy.QtCore import QSettings
from qtpy.QtWidgets import QApplication

from GraphCook.examples.qt_integration import async_eager_qdageditor2 as editor
from myqtx.document_model.document_model import DocumentView, AbstractDocumentWindow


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


async def finish_execution(document: editor.EagerEngineModel) -> None:
    async def wait() -> None:
        while (
            document._script_pending or document._graph_pending
            or document._draining or document._executing
        ):
            await asyncio.sleep(0.01)

    await asyncio.wait_for(wait(), timeout=5)


def test_window_restores_graph_and_restarts_execution(
    qtbot: QtBot, qt_loop: QEventLoop, tmp_path: Path,
) -> None:
    settings_path = str(tmp_path / "settings.ini")
    settings = QSettings(settings_path, QSettings.Format.IniFormat)
    window = editor.MainWindow(settings=settings)
    qtbot.addWidget(window)
    restored_window = editor.MainWindow(
        settings=QSettings(settings_path, QSettings.Format.IniFormat)
    )
    qtbot.addWidget(restored_window)

    try:
        assert isinstance(window, AbstractDocumentWindow)
        assert window.newDocument()
        document = window.activeDocument()
        assert isinstance(document, editor.EagerEngineModel)
        assert isinstance(window._current_document_view, DocumentView)

        document.script_model.setPlainText("def value(): return 42\n")
        qt_loop.run_until_complete(finish_execution(document))
        document.create_node(editor.OperatorHandle("value"))
        qt_loop.run_until_complete(finish_execution(document))
        filename = tmp_path / "example.cook.json"
        document.save_as(filename)
        stamp = document.file_stamp

        document.script_model.setPlainText("def value(): return 43\n# unsaved\n")
        qt_loop.run_until_complete(finish_execution(document))
        expected = document.serialize()
        view = window._current_document_view
        assert window.close()
        assert view.model() is None
        assert not document.worker.is_alive()

        assert restored_window.restoreSession()
        restored = restored_window.activeDocument()
        assert isinstance(restored, editor.EagerEngineModel)
        assert restored.serialize() == expected
        assert restored.path == filename
        assert restored.file_stamp == stamp
        assert filename.read_bytes() != expected

        qt_loop.run_until_complete(finish_execution(restored))
        assert editor.OperatorHandle("value") in restored._operator_signatures
        statuses = restored.graph_model._computed_node_states.values()
        assert [state["status"].value for state in statuses] == [43]
        restored_view = restored_window._current_document_view
        assert restored_window.closeView()
        assert restored_view.model() is None
        assert not restored.worker.is_alive()
    finally:
        window.close()
        restored_window.close()


def test_view_closing_does_not_stop_engine(
    qtbot: QtBot, qt_loop: QEventLoop,
) -> None:
    document = editor.EagerEngineModel()
    view = editor.EagerEngineView()
    qtbot.addWidget(view)
    try:
        view.setModel(document)
        assert view.document() is document
        assert view.close()
        assert document.worker.is_alive()
        view.setModel(None)
        with pytest.raises(RuntimeError, match="No document"):
            view.document()
    finally:
        document.close()
