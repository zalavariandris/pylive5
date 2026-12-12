"""Selective cache invalidation across script reloads."""

from unittest.mock import patch

import networkx as nx
import pytest

from graphcook.engine.eager_observable_engine2 import (
    DirtyStatus,
    EagerExecutionSession,
    EagerGraphExecutorStrategy,
    NodeId,
    OperatorHandle,
    SucceededStatus,
)


def make_session(operators: dict[NodeId, str]) -> EagerExecutionSession:
    graph = nx.MultiDiGraph()
    for node, name in operators.items():
        graph.add_node(node, __operator__=OperatorHandle(name), kwargs={})
    return EagerExecutionSession(strategy=EagerGraphExecutorStrategy, graph=graph)


def run_reloads(
    session: EagerExecutionSession, scripts: list[str]
) -> list[set[NodeId]]:
    """Drive the real run loop synchronously, with cached nodes before each edit."""
    pending = iter(scripts)
    invalidated: list[set[NodeId]] = []

    def wait(timeout: float | None = None) -> bool:
        if timeout == 0:
            script = next(pending, None)
            if script is None:
                return True
            for node in session.nodes():
                session._executor.cache.save(node, 42)
                session._node_status[node] = SucceededStatus(42)
            session.set_script(script)
        else:
            invalidated.append({
                node for node in session.nodes()
                if node not in session._executor.cache
            })
        return False

    with patch.object(session._stop_event, "wait", side_effect=wait):
        session.run()
    return invalidated


def test_body_edit_invalidates_users_and_descendants_only() -> None:
    source, duplicate, downstream, unrelated = map(
        NodeId, ("source", "duplicate", "downstream", "unrelated")
    )
    session = make_session({
        source: "value", duplicate: "value", downstream: "identity", unrelated: "identity"
    })
    session.add_link(source, downstream, "value")
    before = "def value(): return 1\ndef identity(value): return value\n"

    invalidated = run_reloads(session, [before, before.replace("return 1", "return 2")])

    assert invalidated == [set(session.nodes()), {source, duplicate, downstream}]
    assert isinstance(session.node_status(source), DirtyStatus)
    assert isinstance(session.node_status(unrelated), SucceededStatus)


@pytest.mark.parametrize(
    ("before", "after", "changed"),
    [
        ("def value(): return 1", "# comment\ndef value( ):\n    return 1", False),
        ("", "def value(): return 1", True),
        ("def value(): return 1", "# removed", True),
        (
            "default = 1\ndef value(x=default): return x",
            "default = 2\ndef value(x=default): return x",
            True,
        ),
        (
            "def original(): return 1\nvalue = original",
            "def original(): return 2\nvalue = original",
            True,
        ),
        ("from math import sin as value", "from math import sin as value\n# edit", True),
    ],
)
def test_reload_cache_selection(before: str, after: str, changed: bool) -> None:
    node = NodeId("node")
    session = make_session({node: "value"})

    invalidated = run_reloads(session, [before, after])

    assert invalidated[-1] == ({node} if changed else set())


@pytest.mark.parametrize("failure", ["def broken(", "raise RuntimeError('failed')"])
def test_failed_reload_preserves_successful_comparison_source(failure: str) -> None:
    node = NodeId("node")
    session = make_session({node: "value"})
    before = "def value(): return 1\n"
    after = "def value(): return 2\n"

    invalidated = run_reloads(session, [before, after + failure, after])

    assert invalidated == [{node}, set(), {node}]
    assert isinstance(session.get_script_status(), SucceededStatus)


def test_invalidate_nodes_using_accepts_multiple_or_no_operators() -> None:
    first, second, unrelated = map(NodeId, ("first", "second", "unrelated"))
    session = make_session({node: node.id for node in (first, second, unrelated)})
    for node in (first, second, unrelated):
        session._executor.cache.save(node, 42)
    notifications: list[frozenset[NodeId]] = []
    session.events.node_status_changed.connect(notifications.append)

    assert session._invalidate_nodes_using() == frozenset()
    assert set(session._executor.cache) == {first, second, unrelated}

    affected = session._invalidate_nodes_using(OperatorHandle("first"), OperatorHandle("second"))
    assert affected == frozenset({first, second})
    assert set(session._executor.cache) == {unrelated}
    assert notifications == []


def test_graph_edit_methods_preserve_invalidation_notifications() -> None:
    session = EagerExecutionSession(strategy=EagerGraphExecutorStrategy)
    first, second = NodeId("first"), NodeId("second")
    notifications: list[frozenset[NodeId]] = []

    def on_status_changed(nodes: frozenset[NodeId]) -> None:
        assert all(isinstance(session.node_status(node), DirtyStatus) for node in nodes)
        assert all(node not in session._executor.cache for node in nodes)
        notifications.append(nodes)

    session.events.node_status_changed.connect(on_status_changed)
    session.add_node(first)
    session.add_node(second)
    session.add_link(first, second, "value")
    for node in (first, second):
        session._executor.cache.save(node, 42)
    session.set_attribute(first, "x", 1)
    session.unset_attribute(first, "x")
    session.remove_link(first, second, "value")
    session.add_link(first, second, "value")
    session.remove_node(first)
    session.remove_node(second)

    assert notifications == [
        frozenset({first}),
        frozenset({second}),
        frozenset({second}),
        frozenset({first, second}),
        frozenset({first, second}),
        frozenset({second}),
        frozenset({second}),
        frozenset({second}),
    ]
