"""NetworkX storage, validation, snapshots, persistence, and evaluation."""

import json
from threading import Event
from typing import Any

import networkx as nx
import pytest
from psygnal import EmissionInfo

from graphcook.core.cache import MemoryCache
from graphcook.core.graph import Graph
from graphcook.engine.eager_observable_engine2 import (
    EagerExecutionSession,
    Link,
    NodeId,
    NodeStatus,
    OperatorHandle,
    SucceededStatus,
    _NodeConfig,
    _copy_graph,
    _execute_graph,
    deserialize_graph_spec,
)


def test_parallel_links_and_inlet_ownership() -> None:
    session = EagerExecutionSession()
    source, other, target = map(NodeId, ("source", "other", "target"))
    for node in (source, other, target):
        session.add_node(node)
    assert type(session._graph) is nx.MultiDiGraph
    assert session.nodes() == (source, other, target)
    assert session.can_add_link(source, target, "a")
    session.add_link(source, target, "a")
    session.add_link(source, target, "b")
    assert set(session._graph.edges(keys=True)) == {(source, target, "a"), (source, target, "b")}
    assert not session.can_add_link(other, target, "a")
    assert not session.can_add_link(source, target, "a")
    assert not session.can_add_link(NodeId("missing"), target, "c")
    assert not session.can_add_link(source, NodeId("missing"), "c")
    assert session.can_add_link(source, other, "a")

    with pytest.raises(ValueError, match="inlet is occupied"):
        session.add_link(other, target, "a")
    with pytest.raises(ValueError, match="endpoint is missing"):
        session.add_link(NodeId("missing"), target, "c")
    assert NodeId("missing") not in session.nodes()
    session.remove_link(source, target, "a")
    assert list(session.links()) == [Link(source, target, "b")]
    assert session.can_add_link(other, target, "a")


def test_duplicate_and_missing_nodes_are_rejected_without_notifications() -> None:
    session = EagerExecutionSession()
    node, missing = NodeId("node"), NodeId("missing")
    operator = OperatorHandle("value")
    session.add_node(node, operator)
    session.set_attribute(node, "value", 1)
    notifications: list[EmissionInfo] = []
    session.events.all.connect(notifications.append)
    with pytest.raises(ValueError, match="already exists"):
        session.add_node(node, OperatorHandle("different"))
    with pytest.raises(KeyError):
        session.remove_node(missing)
    with pytest.raises(KeyError):
        session.set_attribute(missing, "value", 2)
    with pytest.raises(KeyError):
        session.remove_link(node, node, "missing")
    assert session.nodes() == (node,)
    assert session.operator_of(node) == operator
    assert session.attribute(node, "value") == 1
    assert notifications == []


def test_incident_links_include_both_directions_and_self_links_once() -> None:
    session = EagerExecutionSession()
    source, middle, target, isolated = map(NodeId, ("source", "middle", "target", "isolated"))
    for node in (source, middle, target, isolated):
        session.add_node(node)
    links = [
        Link(source, middle, "a"), Link(source, middle, "b"),
        Link(middle, middle, "self"), Link(middle, target, "value"),
    ]
    for link in links:
        session.add_link(link.source, link.target, link.inlet)
    assert set(session.links()) == set(links)
    incident = list(session.links(middle))
    assert len(incident) == len(links)
    assert set(incident) == set(links)
    assert list(session.links(isolated)) == []
    with pytest.raises(KeyError):
        list(session.links(NodeId("missing")))


def test_snapshots_and_input_edits_have_independent_input_dictionaries() -> None:
    session = EagerExecutionSession()
    source, target = NodeId("source"), NodeId("target")
    session.add_node(source, OperatorHandle("value"))
    session.add_node(target, OperatorHandle("double"))
    session.set_attribute(source, "value", 1)
    session.add_link(source, target, "value")
    snapshot = _copy_graph(session._graph)
    previous_kwargs = session._graph.nodes[source]["kwargs"]
    session.set_attribute(source, "value", 2)
    session.remove_link(source, target, "value")
    session.unset_attribute(source, "value")
    assert previous_kwargs == {"value": 1}
    assert snapshot.nodes[source]["kwargs"] == {"value": 1}
    assert snapshot.has_edge(source, target, "value")
    assert session.operator_of(source) == OperatorHandle("value")
    assert tuple(session.attributes(source)) == ()


@pytest.mark.parametrize("legacy", [False, True])
def test_constructor_copies_supplied_graph(legacy: bool) -> None:
    source, target = NodeId("source"), NodeId("target")
    config = _NodeConfig(__operator__=OperatorHandle("value"), kwargs={"value": 1})
    if legacy:
        graph = Graph[NodeId, _NodeConfig]()
        graph.add_node(source, config)
        graph.add_node(target, config)
        graph.add_link(source, target, "value")
    else:
        graph = nx.MultiDiGraph()
        graph.add_node(source, **config)
        graph.add_node(target, **config)
        graph.add_edge(source, target, key="value")
    session = EagerExecutionSession(graph=graph)
    config["kwargs"]["value"] = 9
    graph.remove_node(target)
    assert type(session._graph) is nx.MultiDiGraph
    assert session.attribute(source, "value") == 1
    assert list(session.links()) == [Link(source, target, "value")]


def serialized_graph() -> dict[str, Any]:
    return {
        "nodes": {
            "source": {"__operator__": "value", "kwargs": {"value": 3}},
            "other": {"__operator__": "value", "kwargs": {"value": 4}},
            "target": {"__operator__": "combine", "kwargs": {}},
        },
        "links": [
            {"source": "source", "target": "target", "inlet": "a"},
            {"source": "source", "target": "target", "inlet": "b"},
        ],
    }


def test_existing_document_format_round_trips() -> None:
    document = {"script": "def value(value): return value", "graph": serialized_graph()}
    session = EagerExecutionSession.fromdict(json.loads(json.dumps(document)))
    assert type(session._graph) is nx.MultiDiGraph
    assert session.asdict() == document
    assert session.attribute(NodeId("source"), "value") == 3


@pytest.mark.parametrize("invalid_link", [
    {"source": "missing", "target": "target", "inlet": "c"},
    {"source": "source", "target": "missing", "inlet": "c"},
    {"source": "other", "target": "target", "inlet": "a"},
    {"source": "source", "target": "target", "inlet": "a"},
    {"source": "source", "target": "target", "inlet": 1},
])
def test_loading_rejects_invalid_links(invalid_link: dict[str, Any]) -> None:
    graph = serialized_graph()
    graph["links"].append(invalid_link)
    with pytest.raises(ValueError):
        deserialize_graph_spec(graph)


def test_evaluation_uses_ancestors_and_parallel_inputs_only() -> None:
    session = EagerExecutionSession()
    source, target, unrelated = map(NodeId, ("source", "target", "unrelated"))
    session.add_node(source, OperatorHandle("value"))
    session.add_node(target, OperatorHandle("combine"))
    session.add_node(unrelated, OperatorHandle("missing"))
    session.set_attribute(source, "value", 3)
    session.set_attribute(target, "a", 100)  # Connected inputs take precedence.
    session.add_link(source, target, "a")
    session.add_link(source, target, "b")
    session.add_link(unrelated, unrelated, "cycle")
    called: list[str] = []
    statuses: list[tuple[NodeId, NodeStatus]] = []

    def value(value: int) -> int:
        called.append("value")
        return value

    def combine(a: int, b: int) -> int:
        called.append("combine")
        return a + b

    results = _execute_graph(
        _copy_graph(session._graph),
        {OperatorHandle("value"): value, OperatorHandle("combine"): combine},
        cache=MemoryCache(),
        callback=lambda node, status: statuses.append((node, status)),
        targets=[target],
    )
    assert results == {source: 3, target: 6}
    assert called == ["value", "combine"]
    assert {node for node, _ in statuses} == {source, target}
    with pytest.raises(nx.NetworkXUnfeasible):
        _execute_graph(
            session._graph, {}, cache=MemoryCache(), callback=lambda node, status: None,
        )


def test_worker_evaluates_connected_graph_and_reacts_to_input_edits() -> None:
    session = EagerExecutionSession(
        "def value(value): return value\ndef combine(a, b): return a + b"
    )
    source, target = NodeId("source"), NodeId("target")
    session.add_node(source, OperatorHandle("value"))
    session.add_node(target, OperatorHandle("combine"))
    session.set_attribute(source, "value", 3)
    session.add_link(source, target, "a")
    session.add_link(source, target, "b")
    completed = Event()

    def on_status_changed(nodes: frozenset[NodeId]) -> None:
        if target in nodes and isinstance(session.node_status(target), SucceededStatus):
            completed.set()

    session.events.node_status_changed.connect(on_status_changed)
    session.set_current_node(target)
    session.start()
    try:
        assert completed.wait(3)
        assert session.node_status(target).value == 6
        completed.clear()
        session.set_attribute(source, "value", 4)
        assert completed.wait(3)
        assert session.node_status(target).value == 8
    finally:
        session.stop()
