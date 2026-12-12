"""Controlled interleavings for snapshots, version checks, and cache commits."""

from collections.abc import Callable, Iterable, Iterator
from threading import Event
from typing import Any

import pytest

from graphcook.engine import eager_observable_engine2 as engine


@pytest.fixture
def session() -> Iterator[engine.EagerExecutionSession]:
    session = engine.EagerExecutionSession(strategy=engine.EagerGraphExecutorStrategy)
    yield session
    session._stop_event.set()
    if session.ident is not None:
        session.join(3)
        assert not session.is_alive()


def add_value_node(session: engine.EagerExecutionSession, name: str, x: int) -> engine.NodeId:
    node = engine.NodeId(name)
    session.add_node(node, engine.OperatorHandle("value"))
    session.set_attribute(node, "x", x)
    return node


def observe_success(
    session: engine.EagerExecutionSession, node: engine.NodeId
) -> tuple[Event, list[Any]]:
    completed = Event()
    values: list[Any] = []

    def on_nodes(nodes: frozenset[engine.NodeId]) -> None:
        status = session.node_status(node)
        if node in nodes and isinstance(status, engine.SucceededStatus):
            values.append(status.value)
            completed.set()

    session.events.node_status_changed.connect(on_nodes)
    return completed, values


def test_attribute_edit_during_call_discards_old_status_and_cache(
    session: engine.EagerExecutionSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, release, active = Event(), Event(), Event()
    calls: list[int] = []

    def value(x: int) -> int:
        calls.append(x)
        if x == 1:
            active.set()
            entered.set()
            try:
                assert release.wait(3)
            finally:
                active.clear()
        return x

    monkeypatch.setattr(engine, "_execute_script", lambda source: {"value": value})
    session.set_script("def value(x): return x")
    node = add_value_node(session, "node", 1)
    session.set_current_node(node)
    completed, values = observe_success(session, node)
    session.start()
    try:
        assert entered.wait(3)
        session.set_attribute(node, "x", 2)
        assert active.is_set(), "Editing must finish while the operator is still blocked"
        assert session.attribute(node, "x") == 2
        assert isinstance(session.node_status(node), engine.DirtyStatus)
        release.set()
        assert completed.wait(3)
        assert values == [2]
        assert calls == [1, 2]
        with session._lock:
            assert session._executor.cache[node] == 2
    finally:
        release.set()


@pytest.mark.parametrize("readd", [False, True])
def test_removing_running_node_cannot_restore_old_data(
    session: engine.EagerExecutionSession, monkeypatch: pytest.MonkeyPatch, readd: bool
) -> None:
    entered, release, returned, settled = Event(), Event(), Event(), Event()
    calls: list[int] = []

    def value(x: int) -> int:
        calls.append(x)
        if len(calls) == 1:
            entered.set()
            assert release.wait(3)
            returned.set()
        return x

    original_wait = session._stop_event.wait

    def wait(timeout: float | None = None) -> bool:
        if timeout == 0 and returned.is_set():
            settled.set()
        return original_wait(timeout)

    monkeypatch.setattr(engine, "_execute_script", lambda source: {"value": value})
    monkeypatch.setattr(session._stop_event, "wait", wait)
    session.set_script("def value(x): return x")
    node = add_value_node(session, "node", 1)
    session.set_current_node(node)
    completed, values = observe_success(session, node)
    session.start()
    try:
        assert entered.wait(3)
        session.remove_node(node)
        if readd:
            add_value_node(session, "node", 2)
            session.set_current_node(node)
        release.set()
        assert settled.wait(3)
        if readd:
            assert completed.wait(3)
            assert values == [2]
            with session._lock:
                assert session._executor.cache[node] == 2
        else:
            assert not completed.is_set()
            assert node not in session.nodes()
            with session._lock:
                assert node not in session._node_status
                assert node not in session._executor.cache
    finally:
        release.set()


def test_source_edit_during_evaluation_rejects_old_operator_result(
    session: engine.EagerExecutionSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, release = Event(), Event()
    original = engine._execute_script
    before = "def value(x): return x"
    after = "def value(x): return x * 10"

    def value(x: int) -> int:
        entered.set()
        assert release.wait(3)
        return x

    def execute(source: str) -> dict[str, Callable]:
        return {"value": value} if source == before else original(source)

    monkeypatch.setattr(engine, "_execute_script", execute)
    session.set_script(before)
    node = add_value_node(session, "node", 2)
    session.set_current_node(node)
    completed, values = observe_success(session, node)
    session.start()
    try:
        assert entered.wait(3)
        session.set_script(after)
        release.set()
        assert completed.wait(3)
        assert values == [20]
        with session._lock:
            assert session._executor.cache[node] == 20
    finally:
        release.set()


def test_link_edit_uses_new_dependencies_and_discards_partial_cache_writes(
    session: engine.EagerExecutionSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, release = Event(), Event()

    def value(x: int) -> int:
        entered.set()
        assert release.wait(3)
        return x

    def double(x: int) -> int:
        return x * 2

    monkeypatch.setattr(engine, "_execute_script", lambda source: {"value": value, "double": double})
    session.set_script("def value(x): return x\ndef double(x): return x * 2")
    source = add_value_node(session, "source", 1)
    target = engine.NodeId("target")
    session.add_node(target, engine.OperatorHandle("double"))
    session.set_attribute(target, "x", 10)
    session.add_link(source, target, "x")
    session.set_current_node(target)
    completed, values = observe_success(session, target)
    session.start()
    try:
        assert entered.wait(3)
        session.remove_link(source, target, "x")
        release.set()
        assert completed.wait(3)
        assert values == [20]
        with session._lock:
            assert source not in session._executor.cache
            assert session._executor.cache[target] == 20
    finally:
        release.set()


def test_selection_change_discards_the_inflight_batch(
    session: engine.EagerExecutionSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, release = Event(), Event()

    def value(x: int) -> int:
        if x == 1:
            entered.set()
            assert release.wait(3)
        return x

    monkeypatch.setattr(engine, "_execute_script", lambda source: {"value": value})
    session.set_script("def value(x): return x")
    first = add_value_node(session, "first", 1)
    second = add_value_node(session, "second", 2)
    session.set_current_node(first)
    completed, values = observe_success(session, second)
    session.start()
    try:
        assert entered.wait(3)
        session.set_current_node(second)
        release.set()
        assert completed.wait(3)
        assert values == [2]
        assert isinstance(session.node_status(first), engine.DirtyStatus)
        with session._lock:
            assert first not in session._executor.cache
    finally:
        release.set()


def test_read_collections_and_signatures_are_snapshots(session: engine.EagerExecutionSession) -> None:
    first = add_value_node(session, "first", 1)
    second = add_value_node(session, "second", 2)
    session.add_link(first, second, "x")
    links = session.links()
    attributes = session.attributes(first)
    nodes = session.nodes()
    session.remove_link(first, second, "x")
    session.set_attribute(first, "extra", 3)
    session.remove_node(second)
    assert tuple(links) == (engine.Link(first, second, "x"),)
    assert tuple(attributes) == ("x",)
    assert nodes == (first, second)

    handle = engine.OperatorHandle("value")
    with session._lock:
        session._update_operator_catalog({
            handle: engine.OperatorSignature("value", {"x": engine.InletSignature(int)}, 0)
        })
    signature = session.operator_signature(handle)
    assert signature is not None
    signature.inlets.clear()
    assert "x" in session.operator_signature(handle).inlets


def test_graph_notifications_allow_reentrant_reads_and_edits(session: engine.EagerExecutionSession) -> None:
    node = add_value_node(session, "node", 1)
    snapshots: list[dict] = []

    def on_attributes(nodes: frozenset[engine.NodeId]) -> None:
        snapshots.append(session.asdict())
        assert session.attribute(node, "x") == 2
        assert tuple(session.links(node)) == ()
        assert session.nodes_using(engine.OperatorHandle("value")) == {node}
        session.set_current_node(node)

    session.events.attributes_changed.connect(on_attributes)
    session.set_attribute(node, "x", 2)
    assert len(snapshots) == 1
    assert session.current_node() == node


def test_stop_from_result_callback_does_not_join_itself(session: engine.EagerExecutionSession) -> None:
    session.set_script("def value(x): return x")
    node = add_value_node(session, "node", 1)
    session.set_current_node(node)
    stopped = Event()

    def on_nodes(nodes: frozenset[engine.NodeId]) -> None:
        if isinstance(session.node_status(node), engine.SucceededStatus):
            session.stop()
            stopped.set()

    session.events.node_status_changed.connect(on_nodes)
    session.start()
    assert stopped.wait(3)


def test_cache_snapshot_survives_invalidation_without_publishing_old_values(
    session: engine.EagerExecutionSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    pause_next, paused, release = Event(), Event(), Event()
    source_calls: list[int] = []

    def value(x: int) -> int:
        source_calls.append(x)
        return x

    def double(x: int) -> int:
        return x * 2

    execute = session._executor.execute

    def pause_execute(
        graph: engine.ExecutionGraphPlan,
        targets: Iterable[engine.NodeId],
        *,
        callback: Callable[[engine.NodeId, engine.NodeStatus], None],
        cache: engine.MemoryCache[engine.NodeId, Any] | None = None,
    ) -> engine.ExecutionResult:
        if pause_next.is_set() and not paused.is_set():
            paused.set()
            assert release.wait(3)
        return execute(graph, targets, callback=callback, cache=cache)

    monkeypatch.setattr(engine, "_execute_script", lambda source: {"value": value, "double": double})
    monkeypatch.setattr(session._executor, "execute", pause_execute)
    session.set_script("def value(x): return x\ndef double(x): return x * 2")
    source = add_value_node(session, "source", 3)
    target = engine.NodeId("target")
    session.add_node(target, engine.OperatorHandle("double"))
    session.add_link(source, target, "x")
    source_ready, _ = observe_success(session, source)
    target_ready, target_values = observe_success(session, target)
    session.set_current_node(source)
    session.start()
    try:
        assert source_ready.wait(3)
        pause_next.set()
        session.set_current_node(target)
        assert paused.wait(3)
        session.set_attribute(source, "x", 4)
        with session._lock:
            assert source not in session._executor.cache
        release.set()
        assert target_ready.wait(3)
        assert target_values == [8]
        assert source_calls == [3, 4]
        with session._lock:
            assert session._executor.cache[source] == 4
            assert session._executor.cache[target] == 8
    finally:
        release.set()
