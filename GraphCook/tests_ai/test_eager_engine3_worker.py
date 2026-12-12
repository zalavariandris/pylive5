"""Worker ownership, request coalescing, cache validity, and owner-thread delivery."""

from collections.abc import Callable, Iterator
from queue import Queue
from threading import Event, Thread, get_ident
from typing import Any

import networkx as nx
import pytest

from graphcook.engine import eager_observable_engine3 as engine


@pytest.fixture
def session_host() -> Iterator[tuple[engine.EagerExecutionSession, Queue[Callable[[], None]]]]:
    callbacks: Queue[Callable[[], None]] = Queue()
    session = engine.EagerExecutionSession(dispatch=callbacks.put)
    yield session, callbacks
    session.stop()
    session.join(3)
    assert not session.is_alive()


def deliver(callbacks: Queue[Callable[[], None]]) -> None:
    callbacks.get(timeout=3)()


def add_value_node(session: engine.EagerExecutionSession, value: int = 1) -> engine.NodeId:
    node = engine.NodeId("node")
    session.add_node(node, engine.OperatorHandle("value"))
    session.set_attribute(node, "x", value)
    session.set_current_node(node)
    return node


def test_snapshot_copies_graph_and_input_mappings() -> None:
    graph = nx.MultiDiGraph()
    node = engine.NodeId("node")
    graph.add_node(node, __operator__=engine.OperatorHandle("value"), kwargs={"x": 1})
    snapshot = engine.snapshot_graph(graph)
    graph.nodes[node]["kwargs"]["x"] = 2
    graph.remove_node(node)
    assert snapshot.nodes[node]["kwargs"] == {"x": 1}


def test_outcomes_are_applied_on_owner_thread(session_host: Any) -> None:
    session, callbacks = session_host
    owner = get_ident()
    notifications: list[int] = []
    session.set_script("def value(x): return x * 2")
    node = add_value_node(session, 3)
    session.events.node_status_changed.connect(lambda nodes: notifications.append(get_ident()))
    session.start()
    callback = callbacks.get(timeout=3)
    assert isinstance(session.node_status(node), engine.DirtyStatus)
    callback()
    assert session.node_status(node).value == 6
    assert notifications == [owner]


def test_old_script_outcome_is_rejected_and_pending_edits_are_coalesced(
    session_host: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, callbacks = session_host
    entered, release = Event(), Event()
    original = engine._execute_script
    seen: list[str] = []
    before = "def first(): return 1"
    intermediate = "def second(): return 2"
    latest = "def third(): return 3"

    def execute(source: str) -> dict[str, Callable]:
        seen.append(source)
        if source == before:
            entered.set()
            assert release.wait(3)
        return original(source)

    monkeypatch.setattr(engine, "_execute_script", execute)
    session.set_script(before)
    session.start()
    try:
        assert entered.wait(3)
        session.set_script(intermediate)
        session.set_script(latest)
    finally:
        release.set()
    deliver(callbacks)
    assert isinstance(session.get_script_status(), engine.DirtyStatus)
    assert not tuple(session.operators())
    deliver(callbacks)
    assert tuple(session.operators()) == (engine.OperatorHandle("third"),)
    assert seen == [before, latest]


def test_edit_during_execution_cannot_restore_an_old_cached_value(
    session_host: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, callbacks = session_host
    entered, release = Event(), Event()
    calls: list[int] = []

    def value(x: int) -> int:
        calls.append(x)
        if x == 1:
            entered.set()
            assert release.wait(3)
        return x

    monkeypatch.setattr(engine, "_execute_script", lambda script: {"value": value})
    session.set_script("def value(x): return x")
    node = add_value_node(session)
    session.start()
    try:
        assert entered.wait(3)
        session.set_attribute(node, "x", 2)
        session.set_attribute(node, "x", 3)
    finally:
        release.set()
    deliver(callbacks)
    assert isinstance(session.node_status(node), engine.DirtyStatus)
    deliver(callbacks)
    assert session.node_status(node).value == 3
    assert calls == [1, 3]


@pytest.mark.parametrize("readd", [False, True])
def test_removing_running_node_does_not_restore_its_status_or_cache(
    session_host: Any, monkeypatch: pytest.MonkeyPatch, readd: bool
) -> None:
    session, callbacks = session_host
    entered, release = Event(), Event()

    def value(x: int) -> int:
        if x == 1:
            entered.set()
            assert release.wait(3)
        return x

    monkeypatch.setattr(engine, "_execute_script", lambda script: {"value": value})
    session.set_script("def value(x): return x")
    node = add_value_node(session)
    session.start()
    try:
        assert entered.wait(3)
        session.remove_node(node)
        if readd:
            add_value_node(session, 2)
    finally:
        release.set()
    deliver(callbacks)
    deliver(callbacks)
    if readd:
        assert session.node_status(node).value == 2
    else:
        assert node not in session.nodes()
        assert node not in session._node_status


def test_formatting_edit_preserves_cache_but_body_edit_invalidates_it(
    session_host: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, callbacks = session_host
    calls: list[int] = []
    original = engine._execute_script

    def execute(source: str) -> dict[str, Callable]:
        functions = original(source)
        function = functions["value"]

        def value(x: int) -> int:
            calls.append(x)
            return function(x)

        return {"value": value}

    monkeypatch.setattr(engine, "_execute_script", execute)
    source = "def value(x): return x"
    session.set_script(source)
    node = add_value_node(session, 2)
    session.start()
    deliver(callbacks)
    session.set_script("# comment\n" + source)
    deliver(callbacks)
    assert calls == [2]
    session.set_script("def value(x): return x * 10")
    deliver(callbacks)
    assert calls == [2, 2]
    assert session.node_status(node).value == 20


def test_failed_script_preserves_baseline_and_worker_recovers(session_host: Any) -> None:
    session, callbacks = session_host
    node = add_value_node(session, 2)
    session.set_script("def value(x): return x")
    session.start()
    deliver(callbacks)
    session.set_script("def value(x): return x * 10\nraise RuntimeError('failed')")
    deliver(callbacks)
    assert isinstance(session.get_script_status(), engine.FailedStatus)
    assert isinstance(session.node_status(node), engine.DirtyStatus)
    session.set_script("def value(x): return x * 10")
    deliver(callbacks)
    assert session.node_status(node).value == 20


@pytest.mark.parametrize("bad_source", ["value = int", "# removed", "def broken("])
def test_loading_and_preparation_errors_do_not_kill_worker(session_host: Any, bad_source: str) -> None:
    session, callbacks = session_host
    node = add_value_node(session, 2)
    session.set_script(bad_source)
    session.start()
    deliver(callbacks)
    assert (
        isinstance(session.get_script_status(), engine.FailedStatus)
        or isinstance(session.node_status(node), engine.FailedStatus)
    )
    assert session.is_alive()
    session.set_script("def value(x): return x")
    deliver(callbacks)
    assert session.node_status(node).value == 2


def test_disconnected_missing_operator_does_not_block_selected_target(session_host: Any) -> None:
    session, callbacks = session_host
    session.add_node(engine.NodeId("unassigned"))
    node = add_value_node(session, 2)
    session.set_script("def value(x): return x")
    session.start()
    deliver(callbacks)
    assert session.node_status(node).value == 2


def test_session_rejects_access_from_another_thread(session_host: Any) -> None:
    session, _ = session_host
    failures: list[Exception] = []

    def edit() -> None:
        try:
            session.set_script("changed")
        except RuntimeError as exc:
            failures.append(exc)

    thread = Thread(target=edit)
    thread.start()
    thread.join(3)
    assert len(failures) == 1
    assert session.get_script() == ""


def test_stop_does_not_block_on_user_code_or_publish_late_results(
    session_host: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, callbacks = session_host
    entered, release = Event(), Event()

    def value(x: int) -> int:
        entered.set()
        assert release.wait(3)
        return x

    monkeypatch.setattr(engine, "_execute_script", lambda script: {"value": value})
    session.set_script("def value(x): return x")
    add_value_node(session)
    session.start()
    try:
        assert entered.wait(3)
        session.stop()
        assert session.is_alive()
    finally:
        release.set()
    session.join(3)
    assert not session.is_alive()
    assert callbacks.empty()


def test_input_edits_invalidate_descendants_but_keep_unrelated_cache(
    session_host: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, callbacks = session_host
    calls: list[tuple[str, int]] = []

    def value(x: int) -> int:
        calls.append(("value", x))
        return x

    def double(x: int) -> int:
        calls.append(("double", x))
        return x * 2

    monkeypatch.setattr(engine, "_execute_script", lambda script: {"value": value, "double": double})
    session.set_script("def value(x): return x\ndef double(x): return x * 2")
    source = add_value_node(session, 1)
    target, unrelated = engine.NodeId("target"), engine.NodeId("unrelated")
    session.add_node(target, engine.OperatorHandle("double"))
    session.add_link(source, target, "x")
    session.add_node(unrelated, engine.OperatorHandle("value"))
    session.set_attribute(unrelated, "x", 100)
    session.set_current_node(unrelated)
    session.start()
    deliver(callbacks)
    session.set_current_node(target)
    deliver(callbacks)
    session.set_attribute(source, "x", 2)
    deliver(callbacks)
    assert session.node_status(target).value == 4
    session.set_current_node(unrelated)
    deliver(callbacks)
    assert calls == [("value", 100), ("value", 1), ("double", 1), ("value", 2), ("double", 2)]


def test_new_outcome_contains_results_from_discarded_outcome(
    session_host: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, callbacks = session_host
    entered, release = Event(), Event()

    def value(x: int) -> int:
        if x == 1:
            entered.set()
            assert release.wait(3)
        return x

    monkeypatch.setattr(engine, "_execute_script", lambda script: {"value": value})
    session.set_script("def value(x): return x")
    first = add_value_node(session)
    second = engine.NodeId("second")
    session.add_node(second, engine.OperatorHandle("value"))
    session.set_attribute(second, "x", 2)
    session.start()
    try:
        assert entered.wait(3)
        session.set_current_node(second)
    finally:
        release.set()
    deliver(callbacks)
    assert isinstance(session.node_status(first), engine.DirtyStatus)
    deliver(callbacks)
    assert session.node_status(first).value == 1
    assert session.node_status(second).value == 2


def test_reentrant_observer_cannot_publish_an_outdated_result(session_host: Any) -> None:
    session, callbacks = session_host
    session.set_script("def value(x): return x")
    node = add_value_node(session)
    session.start()
    old_outcome_callback = callbacks.get(timeout=3)
    session.events.node_status_changed.connect(lambda nodes: old_outcome_callback())
    session.set_attribute(node, "x", 2)
    assert isinstance(session.node_status(node), engine.DirtyStatus)
    deliver(callbacks)
    assert session.node_status(node).value == 2


def test_strategy_processes_requests_synchronously_without_mutating_previous_outcomes() -> None:
    strategy = engine.EagerExecutionStrategy()
    node = engine.NodeId("node")
    graph = nx.MultiDiGraph()
    graph.add_node(node, __operator__=engine.OperatorHandle("value"), kwargs={"x": 2})
    first = strategy.process(engine.ExecutionRequest(
        revision=1,
        script="def value(x): return x * 2",
        graph=engine.snapshot_graph(graph),
        targets=(node,),
        node_revisions={node: 1},
    ))
    assert first.node_statuses[node].value == 4
    assert isinstance(first.script_status, engine.SucceededStatus)

    graph.nodes[node]["kwargs"]["x"] = 3
    second = strategy.process(engine.ExecutionRequest(
        revision=2,
        script="def value(x): return x * 2",
        graph=engine.snapshot_graph(graph),
        targets=(node,),
        node_revisions={node: 2},
    ))
    assert second.node_statuses[node].value == 6
    assert first.node_statuses[node].value == 4
    assert first.revision == 1
    assert second.revision == 2


def test_worker_accepts_a_strategy_with_only_process() -> None:
    owner = get_ident()
    execution_threads: list[int] = []
    outcomes: Queue[engine.ExecutionOutcome] = Queue()

    class OtherStrategy:
        def process(self, request: engine.ExecutionRequest) -> engine.ExecutionOutcome:
            execution_threads.append(get_ident())
            return engine.ExecutionOutcome(
                revision=request.revision,
                signatures={},
                script_status=engine.SucceededStatus(value="other strategy"),
                node_statuses={},
            )

    worker = engine.ExecutionWorker(outcomes.put, strategy=OtherStrategy())
    worker.start()
    try:
        worker.submit(engine.ExecutionRequest(
            revision=10, script="", graph=nx.MultiDiGraph(), targets=(), node_revisions={}
        ))
        outcome = outcomes.get(timeout=3)
        assert outcome.revision == 10
        assert outcome.script_status.value == "other strategy"
        assert execution_threads == [worker.ident]
        assert execution_threads[0] != owner
    finally:
        worker.stop()
        worker.join(3)
        assert not worker.is_alive()
