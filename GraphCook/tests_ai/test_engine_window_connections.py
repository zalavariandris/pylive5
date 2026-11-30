"""Document replacement must rebind every view, action, and selection."""

import asyncio
import json
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from pytestqt.qtbot import QtBot
from qasync import QEventLoop
from qtpy.QtCore import QPointF, Qt
from qtpy.QtWidgets import QApplication

from GraphCook.examples.qt_integration import async_eager_qdageditor2 as editor
from graphcook.core.graph import Graph
from graphcook.eager_observable_engine import NodeId, OperatorHandle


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
def make_model(qt_loop: QEventLoop) -> Iterator[Callable[[str], editor.EngineDocument]]:
    models: list[editor.EngineDocument] = []

    def create(name: str) -> editor.EngineDocument:
        graph = Graph[NodeId, editor._NodeConfig]()
        graph.add_node(NodeId(name), editor._NodeConfig(
            __operator__=OperatorHandle("value"), kwargs={},
        ))
        model = editor.EngineDocument(f"def value(): return {name!r}", graph)
        models.append(model)
        return model

    try:
        yield create
    finally:
        for model in models:
            model.close()


@pytest.fixture
def window(qtbot: QtBot, qt_loop: QEventLoop) -> editor.EngineDocumentWindow:
    window = editor.EngineDocumentWindow()
    qtbot.addWidget(window)
    return window


def test_window_without_model_has_no_active_document_actions(window: editor.EngineDocumentWindow) -> None:
    assert window.document() is None
    assert window.graphselection is None
    assert not window.script_edit.isEnabled()
    for action in (
        window._execute_script_action, window._execute_graph_action,
        window.document_actions.save_action, window.document_actions.save_as_action,
    ):
        assert not action.isEnabled()
    window.graph_edit.requestNode.emit(QPointF(), None)
    window.graph_edit.requestLink.emit("source", "out", "target", "value")
    window.document_actions.save()
    window.document_actions.save_as()
    window.close()


def test_replacement_and_detachment_rebind_all_views_and_selections(
    window: editor.EngineDocumentWindow, make_model: Callable[[str], editor.EngineDocument],
    tmp_path: Path,
) -> None:
    first, second = make_model("first"), make_model("second")
    window.setDocument(first)
    selection = window.graphselection
    assert selection is not None
    assert window.inspector.selectionModel() is selection
    assert window.output_viewer.selectionModel() is selection
    assert window.graph_edit._selection_model is selection
    selection.selectNode("first")
    assert window.inspector._current_node == "first"
    first.save_as(tmp_path / "first.cook.json")

    window.setDocument(second)
    assert window.script_edit.document() is second.script_model
    assert window.operators_view.model() is second.operators
    assert window.graph_edit._model is second.graph_model
    assert window.inspector.model() is second.graph_model
    assert window.output_viewer.model() is second.graph_model
    assert window.graphselection is not selection
    assert window.graphselection.model() is second.graph_model
    assert window.inspector._current_node is None
    assert window.document_actions.document() is second
    assert second.path is None
    assert first.path == tmp_path / "first.cook.json"
    assert first.worker.is_alive()  # setModel only detaches a caller-owned model.

    window.graphselection.selectNode("second")
    assert window.inspector._current_node == "second"
    window.setDocument(None)
    assert window.script_edit.document() is window._empty_script
    assert window.script_edit.toPlainText() == ""
    assert window.operators_view.model() is None
    assert window.graph_edit._model is None
    assert window.inspector.model() is None
    assert window.output_viewer.model() is None
    assert window.graphselection is None
    assert window.document_actions.document() is None
    assert window.inspector.selectionModel() is None
    assert window.output_viewer.selectionModel() is None
    assert second.worker.is_alive()
    assert first.script_model.toPlainText() == "def value(): return 'first'"


def test_actions_and_status_signals_follow_only_current_model(
    window: editor.EngineDocumentWindow, make_model: Callable[[str], editor.EngineDocument],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = make_model("first"), make_model("second")
    calls: list[str] = []
    monkeypatch.setattr(first, "request_script_execution", lambda *_: calls.append("first"))
    monkeypatch.setattr(second, "request_script_execution", lambda *_: calls.append("second"))
    window.setDocument(first)
    # Attaching the syntax highlighter also produces document notifications.
    calls.clear()
    window._execute_script_action.trigger()
    assert calls == ["first"]
    window.setDocument(second)
    window.setDocument(second)
    calls.clear()
    window._execute_script_action.trigger()
    assert calls == ["second"]
    second.graphStatusChanged.emit("current status", False)
    first.graphStatusChanged.emit("stale status", True)
    assert window.statusBar().currentMessage() == "current status"
    window.setDocument(None)
    calls.clear()
    second.scriptStatusChanged.emit("detached status", True)
    window._execute_script_action.trigger()
    assert calls == []
    assert window.statusBar().currentMessage() == ""


def test_graph_requests_follow_replaced_model(
    window: editor.EngineDocumentWindow, make_model: Callable[[str], editor.EngineDocument],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = make_model("first"), make_model("second")
    calls: list[str] = []
    monkeypatch.setattr(first.graph_model, "addLinks", lambda links: calls.append("first"))
    monkeypatch.setattr(second.graph_model, "addLinks", lambda links: calls.append("second"))
    for model in (first, second, None):
        window.setDocument(model)
        window.graph_edit.requestLink.emit("source", "out", "target", "value")
    assert calls == ["first", "second"]


def test_file_actions_round_trip_graph_and_retire_old_worker(
    window: editor.EngineDocumentWindow, make_model: Callable[[str], editor.EngineDocument],
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    original = make_model("original")
    window.setDocument(original)
    target = original.graph_model.addNode(OperatorHandle("wrap"))
    original.graph_model.setInletData(target, "arg", "fallback", Qt.ItemDataRole.EditRole)
    original.graph_model.addLinks([("original", "out", target, "arg")])
    filename = tmp_path / "project.cook.json"
    dialogs: list[str] = []

    def choose_save(*args: object) -> tuple[str, str]:
        dialogs.append("save")
        return str(filename), ""

    monkeypatch.setattr(editor.QFileDialog, "getSaveFileName", choose_save)
    window.document_actions.save_action.trigger()
    assert dialogs == ["save"]
    saved = json.loads(filename.read_text(encoding="utf-8"))
    assert saved["graph"]["nodes"]["original"]["__operator__"] == "value"
    assert saved["graph"]["links"] == [
        {"source": "original", "target": target, "inlet": "arg"},
    ]
    assert original.path == filename

    original.script_model.setPlainText("def value(): return 'edited'")
    window.document_actions.save_action.trigger()
    assert dialogs == ["save"]
    monkeypatch.setattr(
        editor.QFileDialog, "getOpenFileName", lambda *args: (str(filename), ""),
    )
    file_menu = window.menuBar().actions()[0].menu()
    file_menu.actions()[0].trigger()
    replacement = window.document()
    assert replacement is not None and replacement is not original
    assert not original.worker.is_alive()
    assert replacement.script_model.toPlainText() == "def value(): return 'edited'"
    assert list(replacement.graph_model.nodes()) == ["original", target]
    assert list(replacement.graph_model.links()) == [("original", "out", target, "arg")]
    assert replacement.graph_model.nodeData("original", 0) == "value"
    assert replacement.path == filename
    assert window.document_actions.document() is replacement
    assert replacement._script_pending
    window.close()
    assert not replacement.worker.is_alive()


@pytest.mark.parametrize("contents", ["invalid JSON", '{"script": "", "graph": {}}'])
def test_failed_open_keeps_current_document_and_filename(
    window: editor.EngineDocumentWindow, make_model: Callable[[str], editor.EngineDocument],
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, contents: str,
) -> None:
    model = make_model("current")
    window.setDocument(model)
    model.save_as(tmp_path / "current.cook.json")
    broken = tmp_path / "broken.cook.json"
    broken.write_text(contents, encoding="utf-8")
    monkeypatch.setattr(
        editor.QFileDialog, "getOpenFileName", lambda *args: (str(broken), ""),
    )
    window.document_actions.open()
    assert window.document() is model
    assert model.path == tmp_path / "current.cook.json"
    assert window.document_actions.document() is model
    assert model.worker.is_alive()
    assert window.statusBar().currentMessage().startswith("Could not open file:")


def test_cancelled_save_as_preserves_filename(
    window: editor.EngineDocumentWindow, make_model: Callable[[str], editor.EngineDocument],
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    model = make_model("current")
    model.save_as(tmp_path / "current.cook.json")
    window.setDocument(model)
    monkeypatch.setattr(editor.QFileDialog, "getSaveFileName", lambda *args: ("", ""))
    window.document_actions.save_as_action.trigger()
    assert model.path == tmp_path / "current.cook.json"


def test_open_recent_menu_rebinds_the_window_and_retires_the_previous_engine(
    window: editor.EngineDocumentWindow, make_model: Callable[[str], editor.EngineDocument],
    tmp_path: Path,
) -> None:
    first = make_model("first")
    first.save_as(tmp_path / "first.cook.json")
    window.setDocument(first)
    assert window.document_actions.save()
    second = make_model("second")
    window.setDocument(second)

    recent_menu = window.document_actions.open_recent_menu
    file_menu = window.menuBar().actions()[0].menu()
    assert recent_menu in [action.menu() for action in file_menu.actions()]
    recent_menu.aboutToShow.emit()
    recent_menu.actions()[0].trigger()
    restored = window.document()
    assert restored is not None and restored is not first
    assert restored.path == first.path
    assert not second.worker.is_alive()
    assert window.script_edit.document() is restored.script_model
    assert window.graph_edit._model is restored.graph_model
    assert window.document_actions.document() is restored
    assert restored._script_pending
    window.close()
    assert not restored.worker.is_alive()
