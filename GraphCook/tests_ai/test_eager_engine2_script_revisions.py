"""Script revision guards and catalog notification boundaries in engine2."""

from collections.abc import Callable
from threading import Event

import networkx as nx
import pytest

from graphcook.engine import eager_observable_engine2 as engine


def stop_session(session: engine.EagerExecutionSession) -> None:
    session._stop_event.set()
    session.join(3)
    assert not session.is_alive()


@pytest.mark.parametrize("old_load_fails", [False, True])
def test_obsolete_load_cannot_overwrite_a_newer_dirty_script(
    monkeypatch: pytest.MonkeyPatch, old_load_fails: bool
) -> None:
    first_entered, first_release = Event(), Event()
    next_entered, next_release, completed = Event(), Event(), Event()
    before, after = "def before(): return 1", "def after(): return 2"
    session = engine.EagerExecutionSession(strategy=engine.EagerGraphExecutorStrategy, script=before)
    original = engine._execute_script
    failures: list[engine.NodeStatus] = []

    def execute(source: str) -> dict[str, Callable]:
        if source == before:
            first_entered.set()
            assert first_release.wait(3)
            if old_load_fails:
                raise RuntimeError("obsolete failure")
        else:
            next_entered.set()
            assert next_release.wait(3)
        return original(source)

    def on_status(status: engine.NodeStatus) -> None:
        if isinstance(status, engine.FailedStatus):
            failures.append(status)
        if isinstance(status, engine.SucceededStatus):
            completed.set()

    monkeypatch.setattr(engine, "_execute_script", execute)
    session.events.script_status_changed.connect(on_status)
    session.start()
    try:
        assert first_entered.wait(3)
        session.set_script(after)
        first_release.set()
        assert next_entered.wait(3)
        assert isinstance(session.get_script_status(), engine.DirtyStatus)
        assert tuple(session.operators()) == ()
        next_release.set()
        assert completed.wait(3)
        assert tuple(session.operators()) == (engine.OperatorHandle("after"),)
        assert failures == []
    finally:
        first_release.set()
        next_release.set()
        stop_session(session)


def test_catalog_notification_is_emitted_once_and_outside_lock() -> None:
    session = engine.EagerExecutionSession(strategy=engine.EagerGraphExecutorStrategy, script="def value(x=1): return x")
    completed = Event()
    changes: list[tuple[frozenset, frozenset, frozenset]] = []
    lock_available: list[bool] = []

    def on_catalog(added: frozenset, removed: frozenset, updated: frozenset) -> None:
        acquired = session._lock.acquire(blocking=False)
        lock_available.append(acquired)
        if acquired:
            session._lock.release()
        changes.append((added, removed, updated))
        if not acquired:
            completed.set()
        elif len(changes) == 1:
            session.set_script("def value(x=2): return x")
        else:
            completed.set()

    session.events.operators_changed.connect(on_catalog)
    session.start()
    try:
        assert completed.wait(3)
        handle = engine.OperatorHandle("value")
        assert changes == [
            (frozenset({handle}), frozenset(), frozenset()),
            (frozenset(), frozenset(), frozenset({handle})),
        ]
        assert lock_available == [True, True]
    finally:
        stop_session(session)


def test_signature_extraction_failure_uses_guarded_failure_path() -> None:
    session = engine.EagerExecutionSession(strategy=engine.EagerGraphExecutorStrategy, script="value = int")
    failed, recovered = Event(), Event()

    def on_status(status: engine.NodeStatus) -> None:
        if isinstance(status, engine.FailedStatus):
            failed.set()
        elif isinstance(status, engine.SucceededStatus):
            recovered.set()

    session.events.script_status_changed.connect(on_status)
    session.start()
    try:
        assert failed.wait(3)
        assert session.is_alive()
        session.set_script("def value(): return 1")
        assert recovered.wait(3)
        assert tuple(session.operators()) == (engine.OperatorHandle("value"),)
    finally:
        stop_session(session)


def test_failed_new_source_does_not_evaluate_old_or_discarded_callables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = "def value(): return 1"
    obsolete = "def value(): return 2"
    broken = "raise RuntimeError('newer source failed')"
    node = engine.NodeId("node")
    graph = nx.MultiDiGraph()
    graph.add_node(node, __operator__=engine.OperatorHandle("value"), kwargs={})
    session = engine.EagerExecutionSession(strategy=engine.EagerGraphExecutorStrategy, script=first, graph=graph)
    completed, failed_cycle = Event(), Event()
    original = engine._execute_script
    original_wait = session._stop_event.wait

    def wait(timeout: float | None = None) -> bool:
        if timeout and isinstance(session.get_script_status(), engine.FailedStatus):
            failed_cycle.set()
        return original_wait(timeout)

    def execute(source: str) -> dict[str, Callable]:
        if source == obsolete:
            session.set_script(broken)
        return original(source)

    def on_catalog(added: frozenset, removed: frozenset, updated: frozenset) -> None:
        session.set_script(obsolete)

    def on_status(status: engine.NodeStatus) -> None:
        if isinstance(status, engine.FailedStatus):
            session.set_current_node(node)

    def on_nodes(nodes: frozenset[engine.NodeId]) -> None:
        if isinstance(session.node_status(node), engine.SucceededStatus):
            completed.set()

    monkeypatch.setattr(engine, "_execute_script", execute)
    monkeypatch.setattr(session._stop_event, "wait", wait)
    session.events.operators_changed.connect(on_catalog)
    session.events.script_status_changed.connect(on_status)
    session.events.node_status_changed.connect(on_nodes)
    session.start()
    try:
        assert failed_cycle.wait(3)
        assert not completed.is_set()
        assert isinstance(session.node_status(node), engine.DirtyStatus)
        session.set_script(first)
        assert completed.wait(3)
        assert session.node_status(node).value == 1
    finally:
        stop_session(session)


def test_run_emits_script_and_node_notifications_outside_lock() -> None:
    session = engine.EagerExecutionSession(
        strategy=engine.EagerGraphExecutorStrategy,
        script="def value(): return 42",
    )
    node = engine.NodeId("node")
    session.add_node(node, engine.OperatorHandle("value"))
    session.set_current_node(node)
    completed = Event()
    script_lock_available: list[bool] = []
    node_lock_available: list[bool] = []

    def check_lock() -> bool:
        acquired = session._lock.acquire(blocking=False)
        if acquired:
            session._lock.release()
        return acquired

    def on_script(status: engine.NodeStatus) -> None:
        if isinstance(status, engine.SucceededStatus):
            script_lock_available.append(check_lock())

    def on_nodes(nodes: frozenset[engine.NodeId]) -> None:
        node_lock_available.append(check_lock())
        if isinstance(session.node_status(node), engine.SucceededStatus):
            completed.set()

    session.events.script_status_changed.connect(on_script)
    session.events.node_status_changed.connect(on_nodes)
    session.start()
    try:
        assert completed.wait(3)
        assert script_lock_available == [True]
        assert node_lock_available == [True, True]  # Invalidation, then evaluation.
        assert session.node_status(node).value == 42
    finally:
        stop_session(session)


def test_script_success_observer_can_submit_another_edit() -> None:
    first, second = "def first(): return 1", "def second(): return 2"
    session = engine.EagerExecutionSession(
        strategy=engine.EagerGraphExecutorStrategy, script=first
    )
    completed = Event()
    successes: list[str] = []

    def on_status(status: engine.NodeStatus) -> None:
        if isinstance(status, engine.SucceededStatus):
            successes.append(session.get_script())
            if len(successes) == 1:
                session.set_script(second)
            else:
                completed.set()

    session.events.script_status_changed.connect(on_status)
    session.start()
    try:
        assert completed.wait(3)
        assert successes == [first, second]
        assert tuple(session.operators()) == (engine.OperatorHandle("second"),)
    finally:
        stop_session(session)
