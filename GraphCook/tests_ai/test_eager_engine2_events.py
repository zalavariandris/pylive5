"""Session event contracts and their Qt editor consumers."""

import importlib
import sys
import threading
from types import ModuleType
from typing import Any

import pytest
from psygnal import EmissionInfo
from pytestqt.qtbot import QtBot
from qtpy.QtCore import QObject, QThread, Signal
from qtpy.QtWidgets import QApplication

from graphcook.engine.eager_observable_engine2 import (
    EagerExecutionSession,
    Link,
    NodeId,
    NodeStatus,
    OperatorHandle,
    OperatorSignature,
    SessionEvents,
    SucceededStatus,
)


def test_graph_notifications_describe_only_affected_collections() -> None:
    session = EagerExecutionSession()
    events: list[EmissionInfo] = []
    session.events.all.connect(events.append)
    source, target = NodeId("source"), NodeId("target")
    empty = frozenset()
    link = Link(source, target, "value")

    session.add_node(source)
    session.add_node(target)
    session.set_attribute(target, "value", 1)
    session.unset_attribute(target, "value")
    session.add_link(source, target, "value")
    session.remove_link(source, target, "value")
    session.add_link(source, target, "value")
    session.remove_node(source)
    session.remove_node(target)

    assert [(event.signal.name, event.args) for event in events] == [
        ("nodes_changed", (frozenset({source}), empty)),
        ("nodes_changed", (frozenset({target}), empty)),
        ("attributes_changed", (frozenset({target}),)),
        ("attributes_changed", (frozenset({target}),)),
        ("links_changed", (frozenset({link}), empty)),
        ("links_changed", (empty, frozenset({link}))),
        ("links_changed", (frozenset({link}), empty)),
        ("nodes_changed", (empty, frozenset({source}))),
        ("links_changed", (empty, frozenset({link}))),
        ("nodes_changed", (empty, frozenset({target}))),
    ]
    assert all(isinstance(arg, frozenset) for event in events for arg in event.args)


def test_catalog_emits_batched_added_removed_updated_handles() -> None:
    session = EagerExecutionSession()
    changes: list[tuple[frozenset, frozenset, frozenset]] = []
    session.events.operators_changed.connect(
        lambda added, removed, updated: changes.append((added, removed, updated))
    )
    first, second, third = map(OperatorHandle, ("first", "second", "third"))
    first_signature = OperatorSignature("first", {}, 1)
    session._operator_catalog.replace({
        first: first_signature,
        second: OperatorSignature("second", {}, 1),
    })
    session._operator_catalog.replace({
        first: OperatorSignature("first", {}, 2),
        third: OperatorSignature("third", {}, 1),
    })

    assert changes == [
        (frozenset({first, second}), frozenset(), frozenset()),
        (frozenset({third}), frozenset({second}), frozenset({first})),
    ]


def test_status_changes_include_added_updated_and_removed_nodes() -> None:
    session = EagerExecutionSession()
    changes: list[frozenset[NodeId]] = []
    session.events.node_status_changed.connect(changes.append)
    first, second, third = map(NodeId, ("first", "second", "third"))
    session._statuses.update({first: SucceededStatus(1), second: SucceededStatus(2)})
    session._statuses.replace({first: SucceededStatus(3), third: SucceededStatus(4)})

    assert changes == [frozenset({first, second}), frozenset({first, second, third})]
    assert all(isinstance(change, frozenset) for change in changes)


def test_empty_collection_changes_are_not_forwarded() -> None:
    session = EagerExecutionSession()
    events: list[EmissionInfo] = []
    session.events.all.connect(events.append)
    session._graph.notify({"nodes": {"kind": "map"}, "links": {"kind": "set"}})
    session._operator_catalog.notify({"kind": "map"})
    session._statuses.notify({"kind": "map"})
    assert events == []


def test_value_events_and_session_isolation() -> None:
    session, other = EagerExecutionSession(), EagerExecutionSession()
    assert isinstance(session.events, SessionEvents)
    assert session.events is not other.events
    events: list[EmissionInfo] = []
    other_events: list[EmissionInfo] = []
    session.events.all.connect(events.append)
    other.events.all.connect(other_events.append)
    status = SucceededStatus(None)
    session.set_script("value = 1")
    session._script_status.set(status)
    session.set_current_node(NodeId("selected"))

    assert [(event.signal.name, event.args) for event in events] == [
        ("script_changed", ("value = 1",)),
        ("script_status_changed", (status,)),
        ("current_node_changed", ()),
    ]
    assert other_events == []


@pytest.fixture
def editor(qapp: QApplication) -> ModuleType:
    # The executable example installs process-exit hooks on import. Restore the
    # test runner's hooks before exercising its classes so failures are reported.
    sys_hook, thread_hook = sys.excepthook, threading.excepthook
    try:
        module = importlib.import_module("GraphCook.examples.qt_integration.async_eager_qdageditor4")
    finally:
        sys.excepthook, threading.excepthook = sys_hook, thread_hook
    return module


def test_worker_notifications_reach_qt_models(editor: ModuleType, qtbot: QtBot) -> None:
    handler_threads: list[threading.Thread] = []

    class CatalogModel(editor.OperatorCatalogModel):
        def _reset(self) -> None:
            handler_threads.append(threading.current_thread())
            super()._reset()

    class GraphModel(editor.SessionGraphModel):
        def _on_node_statuses_changed(self, changed: frozenset[NodeId]) -> None:
            handler_threads.append(threading.current_thread())
            super()._on_node_statuses_changed(changed)

    session = EagerExecutionSession("def value(): return 42")
    node = NodeId("node")
    session.add_node(node, OperatorHandle("value"))
    catalog = CatalogModel(session)
    graph = GraphModel(session)
    resets: list[QThread] = []
    graph_changes: list[tuple[Any, ...]] = []
    catalog.modelReset.connect(lambda: resets.append(QThread.currentThread()))
    graph.nodesDataChanged.connect(lambda *args: graph_changes.append(args))
    session.set_current_node(node)
    session.start()
    try:
        qtbot.waitUntil(lambda: catalog.rowCount() == 1 and bool(graph_changes), timeout=3000)
        assert catalog.data(catalog.index(0, 0)) == "value"
        assert session.node_status(node).value == 42
        assert graph_changes[-1] == (["node"], [1], [])
        assert resets == [catalog.thread()]

        previous_resets = len(resets)
        session.set_current_node(None)
        session.set_script("def value(number=1): return number")
        qtbot.waitUntil(lambda: len(resets) > previous_resets, timeout=3000)
        assert "number" in session.operator_signature(OperatorHandle("value")).inlets

        session.set_script("")
        qtbot.waitUntil(lambda: catalog.rowCount() == 0, timeout=3000)
        assert all(thread == catalog.thread() for thread in resets)
        assert handler_threads
        assert all(thread is threading.main_thread() for thread in handler_threads)
    finally:
        session.stop()


def test_script_view_receives_grouped_events(editor: ModuleType, qtbot: QtBot) -> None:
    handler_threads: list[threading.Thread] = []

    class ScriptView(editor.ScriptView):
        def on_script_changed(self, new_script: str) -> None:
            handler_threads.append(threading.current_thread())
            super().on_script_changed(new_script)

        def on_script_status_changed(self, new_status: NodeStatus) -> None:
            handler_threads.append(threading.current_thread())
            super().on_script_status_changed(new_status)

    session = EagerExecutionSession()
    view = ScriptView(session)
    qtbot.addWidget(view)
    session.set_script("value = 5")
    assert view._editor_widget.toPlainText() == "value = 5"
    session._script_status.set(SucceededStatus(None, duration_seconds=0.25))
    assert "0.25" in view.statusbar.currentMessage()

    def update_from_worker() -> None:
        session.set_script("value = 6")
        session._script_status.set(SucceededStatus(None, duration_seconds=0.5))

    worker = threading.Thread(target=update_from_worker)
    worker.start()
    worker.join(timeout=3)
    assert not worker.is_alive()
    assert view._editor_widget.toPlainText() == "value = 5"
    assert len(handler_threads) == 2
    qtbot.waitUntil(lambda: len(handler_threads) == 4, timeout=3000)
    assert view._editor_widget.toPlainText() == "value = 6"
    assert "0.5" in view.statusbar.currentMessage()
    assert all(thread is threading.main_thread() for thread in handler_threads)


def test_document_changes_are_forwarded_once(editor: ModuleType, qtbot: QtBot) -> None:
    class DocumentObserver(QObject):
        documentChanged = Signal(object)

    observer = DocumentObserver()
    changed: list[EagerExecutionSession] = []
    observer.documentChanged.connect(changed.append)
    session = editor.MainWindow.deserializeDocumentModel(observer, None)
    source, target = NodeId("source"), NodeId("target")
    session.set_script("value = 1")
    assert changed == [session]
    session.add_node(source)
    session.add_node(target)
    session.set_attribute(target, "value", 1)
    session.add_link(source, target, "value")
    assert changed == [session] * 5

    worker = threading.Thread(target=session.set_script, args=("value = 2",))
    worker.start()
    worker.join(timeout=3)
    assert not worker.is_alive()
    assert changed == [session] * 5
    qtbot.waitUntil(lambda: len(changed) == 6, timeout=3000)
