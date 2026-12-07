"""Whole attribute replacements and per-key edits have distinct event shapes."""

from collections.abc import Mapping
from types import MappingProxyType
from typing import TypedDict, cast

import pytest

from graphcook.core.changes import apply_change
from graphcook.core.graph import Graph, GraphProtocol, Link, topological_sort
from graphcook.core.observable_graph import GraphChange, ObservableGraph


@pytest.mark.parametrize("graph_type", [Graph, ObservableGraph])
def test_graph_owns_attributes_and_exposes_read_only_views(
    graph_type: type[Graph[int, Mapping[str, object]]],
) -> None:
    graph = graph_type()
    nested = [1]
    original: dict[str, object] = {"x": 1, "nested": nested}
    graph.add_node(1, MappingProxyType(original))
    graph.add_node(2, {})
    graph.add_link(1, 2, "input")
    protocol: GraphProtocol[int, Mapping[str, object]] = graph
    view = protocol.attributes(1)

    original["x"] = 99
    assert view["x"] == 1
    with pytest.raises(TypeError):
        view["x"] = 99  # type: ignore[index]
    nested.append(2)
    assert view["nested"] is nested

    graph.update_attributes(1, x=2)
    graph.update_attributes(1, y=3)
    assert view == {"x": 2, "y": 3, "nested": [1, 2]}
    replacement: dict[str, object] = {"replacement": True}
    graph.set_attributes(1, replacement)
    replacement["replacement"] = False
    assert graph.attributes(1) == {"replacement": True}
    assert view == {"x": 2, "y": 3, "nested": [1, 2]}
    assert tuple(graph.links()) == (Link(1, 2, "input"),)
    assert topological_sort(graph) == (1, 2)


def test_replacement_and_attribute_edits_emit_one_distinct_change_each() -> None:
    graph = ObservableGraph[str, dict[str, object]]()
    events: list[GraphChange[str, dict[str, object]]] = []
    graph.listen(events.append)
    graph.add_node("a", {"x": 1, "untouched": True})

    graph.update_attributes("a", x=2)
    assert events[-1]["nodes"]["updated"]["a"] == {
        "kind": "map", "added": {},
        "updated": {"x": {"kind": "value", "old": 1, "new": 2}},
    }
    graph.update_attributes("a", new=None)
    assert events[-1]["nodes"]["updated"]["a"] == {
        "kind": "map", "added": {"new": None}, "updated": {},
    }
    graph.update_attributes("a", x=3, enabled=False)
    assert events[-1]["nodes"]["updated"]["a"] == {
        "kind": "map", "added": {"enabled": False},
        "updated": {"x": {"kind": "value", "old": 2, "new": 3}},
    }
    graph.set_attributes("a", {"x": 4})
    assert events[-1]["nodes"]["updated"]["a"] == {
        "kind": "value",
        "old": {"x": 3, "untouched": True, "new": None, "enabled": False},
        "new": {"x": 4},
    }
    graph.unset_attribute("a", "x")
    assert events[-1]["nodes"]["updated"]["a"] == {
        "kind": "map", "removed": {"x": 4},
    }
    graph.set_attributes("a", {"alias": True})
    assert events[-1]["nodes"]["updated"]["a"] == {
        "kind": "value", "old": {}, "new": {"alias": True},
    }
    assert len(events) == 7


def test_mixed_events_replay_completed_graph_mutations() -> None:
    graph = ObservableGraph[int, dict[str, object]]()
    events: list[GraphChange[int, dict[str, object]]] = []
    replica_nodes: object = {}
    replica_links: object = set()

    def replay(change: GraphChange[int, dict[str, object]]) -> None:
        nonlocal replica_nodes, replica_links
        events.append(change)
        if "nodes" in change:
            replica_nodes = apply_change(replica_nodes, change["nodes"])
        if "links" in change:
            replica_links = apply_change(replica_links, change["links"])
        assert replica_nodes == {node: dict(graph.attributes(node)) for node in graph.nodes()}
        assert replica_links == set(graph.links())

    graph.listen(replay)
    graph.add_node(1, {"label": "before"})
    graph.add_node(2, {})
    graph.add_link(1, 2, "input")
    graph.add_link(1, 1, "self")
    graph.set_attributes(1, {"label": "after"})
    graph.update_attributes(1, label="edited", added=True)
    graph.update_attributes(2, label=None)
    graph.unset_attribute(1, "added")
    before_removal = len(events)
    graph.remove_node(1)

    assert len(events) == before_removal + 1
    assert events[-1]["links"]["removed"] == {
        Link(1, 2, "input"), Link(1, 1, "self"),
    }
    assert events[0]["nodes"]["added"][1] == {"label": "before"}
    assert events[4]["nodes"]["updated"][1] == {
        "kind": "value", "old": {"label": "before"}, "new": {"label": "after"},
    }


@pytest.mark.parametrize("graph_type", [Graph, ObservableGraph])
def test_attribute_names_do_not_collide_with_method_parameters(
    graph_type: type[Graph[str, dict[str, object]]],
) -> None:
    graph = graph_type()
    graph.add_node("a", {})
    graph.update_attributes("a", node="first")
    graph.update_attributes("a", node="second", attributes=1, key=2, value=3)
    graph.update_attributes("a", **{"display name": "label"})
    assert graph.attributes("a") == {
        "node": "second", "attributes": 1, "key": 2, "value": 3,
        "display name": "label",
    }


@pytest.mark.parametrize("invalid", [{1: "value"}, [("key", 1)], None])
def test_invalid_attribute_mappings_do_not_mutate_or_notify(invalid: object) -> None:
    graph = ObservableGraph[str, Mapping[str, object]]()
    graph.add_node("a", {"keep": True})
    events: list[GraphChange[str, Mapping[str, object]]] = []
    graph.listen(events.append)
    invalid_mapping = cast(Mapping[str, object], invalid)

    with pytest.raises(TypeError):
        graph.add_node("invalid", invalid_mapping)
    with pytest.raises(TypeError):
        graph.set_attributes("a", invalid_mapping)
    with pytest.raises(TypeError):
        graph.set_attributes("a", invalid_mapping)

    assert graph.nodes() == ("a",)
    assert graph.attributes("a") == {"keep": True}
    assert events == []


@pytest.mark.parametrize("invalid_key", [1, None, ("key",)])
def test_attribute_keys_must_be_strings(invalid_key: object) -> None:
    graph = ObservableGraph[int, dict[str, object]]()
    graph.add_node(1, {})
    events: list[GraphChange[int, dict[str, object]]] = []
    graph.listen(events.append)

    with pytest.raises(TypeError):
        graph.update_attributes(1, **{cast(str, invalid_key): 42})
    with pytest.raises(TypeError):
        graph.update_attributes(1, **{cast(str, invalid_key): None})

    assert graph.attributes(1) == {}
    assert events == []


@pytest.mark.parametrize("graph_type", [Graph, ObservableGraph])
def test_attribute_mutations_require_an_existing_node(
    graph_type: type[Graph[str, dict[str, object]]],
) -> None:
    graph = graph_type()
    with pytest.raises(KeyError):
        graph.set_attributes("missing", {})
    with pytest.raises(KeyError):
        graph.set_attributes("missing", {})
    with pytest.raises(KeyError):
        graph.update_attributes("missing", x=1)
    with pytest.raises(KeyError):
        graph.update_attributes("missing")
    with pytest.raises(KeyError):
        graph.unset_attribute("missing", "x")
    assert graph.nodes() == ()


def test_empty_edits_do_not_notify_and_assignments_do_not_compare_values() -> None:
    class OpaqueValue:
        def __eq__(self, other: object) -> bool:
            raise AssertionError("Graph must not compare attribute values")

    graph = ObservableGraph[str, dict[str, object]]()
    value = OpaqueValue()
    graph.add_node("a", {"value": value})
    events: list[GraphChange[str, dict[str, object]]] = []
    unsubscribe = graph.listen(events.append)
    graph.update_attributes("a")
    graph.unset_attribute("a", "missing")
    assert events == []

    graph.update_attributes("a", value=value)
    graph.set_attributes("a", {"value": value})
    assert len(events) == 2
    assert events[0]["nodes"]["updated"]["a"]["kind"] == "map"
    assert events[1]["nodes"]["updated"]["a"]["kind"] == "value"
    unsubscribe()
    graph.unset_attribute("a", "value")
    assert len(events) == 2


def test_typed_dict_schema_can_be_used_for_attributes_and_events() -> None:
    class Attributes(TypedDict):
        label: str

    graph = ObservableGraph[str, Attributes]()
    events: list[GraphChange[str, Attributes]] = []
    graph.listen(events.append)
    graph.add_node("a", {"label": "before"})
    graph.set_attributes("a", {"label": "after"})
    assert graph.attributes("a")["label"] == "after"
    replacement = events[-1]["nodes"]["updated"]["a"]
    assert replacement["kind"] == "value"
    assert replacement["old"] == {"label": "before"}
    assert replacement["new"] == {"label": "after"}
