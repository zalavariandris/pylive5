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
    DirtyStatus,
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

    document_events = [event for event in events if event.signal.name != "node_status_changed"]
    assert [(event.signal.name, event.args) for event in document_events] == [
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


def test_invalidation_publishes_statuses_after_clearing_cached_results() -> None:
    session = EagerExecutionSession()
    first, second = NodeId("first"), NodeId("second")
    session.add_node(first)
    session.add_node(second)
    session.add_link(first, second, "value")
    session._node_statuse.update({first: SucceededStatus(1), second: SucceededStatus(2)})
    session._node_cache.save(first, 1)
    session._node_cache.save(second, 2)
    changes: list[frozenset[NodeId]] = []

    def on_status_changed(nodes: frozenset[NodeId]) -> None:
        assert all(isinstance(session.node_status(node), DirtyStatus) for node in nodes)
        assert all(node not in session._node_cache for node in nodes)
        changes.append(nodes)

    session.events.node_status_changed.connect(on_status_changed)
    session.set_attribute(first, "value", 3)

    assert changes == [frozenset({first, second})]
    assert all(isinstance(change, frozenset) for change in changes)


def test_empty_collection_changes_are_not_forwarded() -> None:
    session = EagerExecutionSession()
    events: list[EmissionInfo] = []
    session.events.all.connect(events.append)
    session._operator_catalog.notify({"kind": "map"})
    session._invalidate_nodes()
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
    session._update_script_status(status)
    session.set_current_node(NodeId("selected"))

    assert [(event.signal.name, event.args) for event in events] == [
        ("script_status_changed", (DirtyStatus(),)),
        ("script_changed", ("value = 1",)),
        ("script_status_changed", (status,)),
        ("current_node_changed", ()),
    ]
    assert other_events == []


def test_script_edit_invalidates_before_notifying_and_without_listeners() -> None:
    session = EagerExecutionSession()
    operator = OperatorHandle("value")
    session._operator_catalog[operator] = OperatorSignature("value", {}, 1)
    session._update_script_status(SucceededStatus(None))
    observed: list[str] = []

    def record_change(event: EmissionInfo) -> None:
        assert session.get_script() == "value = 1"
        assert isinstance(session.get_script_status(), DirtyStatus)
        assert session._operators_dirty == {operator}
        observed.append(event.signal.name)

    session.events.all.connect(record_change)
    session.set_script("value = 1")
    assert observed == ["script_status_changed", "script_changed"]
    session.set_script("value = 1")
    assert observed == ["script_status_changed", "script_changed"]

    session.events.all.disconnect(record_change)
    session._update_script_status(SucceededStatus(None))
    session._operators_dirty.clear()
    with session.events.script_changed.blocked():
        session.set_script("value = 2")
    assert isinstance(session.get_script_status(), DirtyStatus)
    assert session._operators_dirty == {operator}


def test_stopping_worker_does_not_disable_edit_invalidation() -> None:
    session = EagerExecutionSession()
    node = NodeId("node")
    session.add_node(node)
    session._node_statuse[node] = SucceededStatus(1)
    session._node_cache.save(node, 1)
    changes: list[frozenset[NodeId]] = []
    session.events.node_status_changed.connect(changes.append)

    session.stop()
    session.stop()
    session.set_attribute(node, "value", 2)
    assert session.attribute(node, "value") == 2
    assert session.node_status(node) == DirtyStatus()
    assert node not in session._node_cache
    assert changes == [frozenset({node})]


@pytest.mark.parametrize("operation", ["add_link", "remove_link", "set_attribute", "unset_attribute"])
def test_graph_edit_invalidates_dependents_before_notifications(operation: str) -> None:
    session = EagerExecutionSession()
    source, target, leaf, unrelated = map(NodeId, ("source", "target", "leaf", "unrelated"))
    for node in (source, target, leaf, unrelated):
        session.add_node(node)
    session.add_link(target, leaf, "value")
    session.set_attribute(target, "value", 1)
    if operation == "remove_link":
        session.add_link(source, target, "value")
    for node in session.nodes():
        session._node_statuse[node] = SucceededStatus(1)
        session._node_cache.save(node, 1)

    notifications: list[str] = []

    def observe(event: EmissionInfo) -> None:
        for node in (target, leaf):
            assert session.node_status(node) == DirtyStatus()
            assert node not in session._node_cache
        for node in (source, unrelated):
            assert session.node_status(node) == SucceededStatus(1)
            assert session._node_cache[node] == 1
        notifications.append(event.signal.name)

    session.events.all.connect(observe)
    if operation == "add_link":
        session.add_link(source, target, "value")
    elif operation == "remove_link":
        session.remove_link(source, target, "value")
    elif operation == "set_attribute":
        session.set_attribute(target, "value", 2)
    else:
        session.unset_attribute(target, "value")

    document_signal = "links_changed" if operation.endswith("link") else "attributes_changed"
    assert notifications == ["node_status_changed", document_signal]


def test_remove_node_cleans_state_and_invalidates_only_surviving_dependents() -> None:
    session = EagerExecutionSession()
    upstream, removed, target, leaf = map(NodeId, ("upstream", "removed", "target", "leaf"))
    operator = OperatorHandle("value")
    for node in (upstream, removed, target, leaf):
        session.add_node(node, operator)
    session.add_link(upstream, removed, "value")
    session.add_link(removed, removed, "self")
    session.add_link(removed, target, "value")
    session.add_link(removed, target, "other")
    session.add_link(target, leaf, "value")
    session.set_current_node(removed)
    for node in session.nodes():
        session._node_statuse[node] = SucceededStatus(1)
        session._node_cache.save(node, 1)
    notifications: list[str] = []

    def observe(event: EmissionInfo) -> None:
        assert removed not in session.nodes()
        assert removed not in session._node_statuse
        assert removed not in session._node_cache
        assert session.current_node() is None
        assert all(session.operator_of(node) == operator for node in session.nodes())
        for node in (target, leaf):
            assert session.node_status(node) == DirtyStatus()
            assert node not in session._node_cache
        assert session.node_status(upstream) == SucceededStatus(1)
        assert session._node_cache[upstream] == 1
        notifications.append(event.signal.name)

    session.events.all.connect(observe)
    session.remove_node(removed)
    assert notifications == [
        "node_status_changed", "nodes_changed", "links_changed", "current_node_changed"
    ]
    assert list(session.links()) == [Link(target, leaf, "value")]


def test_rejected_link_does_not_invalidate_or_notify() -> None:
    session = EagerExecutionSession()
    source, target = NodeId("source"), NodeId("target")
    session.add_node(source)
    session.add_node(target)
    session.add_link(source, target, "value")
    session._node_statuse[target] = SucceededStatus(1)
    session._node_cache.save(target, 1)
    notifications: list[EmissionInfo] = []
    session.events.all.connect(notifications.append)

    with pytest.raises(ValueError, match="inlet is occupied"):
        session.add_link(source, target, "value")
    with pytest.raises(KeyError):
        session.remove_link(source, target, "missing")
    assert session.node_status(target) == SucceededStatus(1)
    assert session._node_cache[target] == 1
    assert notifications == []


def test_graph_edit_invalidation_does_not_depend_on_public_signals() -> None:
    session = EagerExecutionSession()
    node = NodeId("node")
    session.add_node(node)
    session._node_statuse[node] = SucceededStatus(1)
    session._node_cache.save(node, 1)

    with session.events.all.blocked():
        session.set_attribute(node, "value", 2)
    assert session.node_status(node) == DirtyStatus()
    assert node not in session._node_cache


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
    session._update_script_status(SucceededStatus(None, duration_seconds=0.25))
    assert "0.25" in view.statusbar.currentMessage()

    def update_from_worker() -> None:
        session.set_script("value = 6")
        session._update_script_status(SucceededStatus(None, duration_seconds=0.5))

    worker = threading.Thread(target=update_from_worker)
    worker.start()
    worker.join(timeout=3)
    assert not worker.is_alive()
    assert view._editor_widget.toPlainText() == "value = 5"
    assert len(handler_threads) == 3
    qtbot.waitUntil(lambda: len(handler_threads) == 6, timeout=3000)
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
    session.add_node(source, OperatorHandle("source"))
    session.add_node(target, OperatorHandle("target"))
    session.set_attribute(target, "value", 1)
    session.add_link(source, target, "value")
    assert changed == [session] * 5

    document = session.asdict()
    session.set_current_node(target)
    session._update_script_status(SucceededStatus(None))
    session._invalidate_nodes(source)
    assert changed == [session] * 5
    assert session.asdict() == document

    worker = threading.Thread(target=session.set_script, args=("value = 2",))
    worker.start()
    worker.join(timeout=3)
    assert not worker.is_alive()
    assert changed == [session] * 5
    qtbot.waitUntil(lambda: len(changed) == 6, timeout=3000)
